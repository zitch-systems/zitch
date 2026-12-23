import { useEffect, useState } from "react";
import { AppState, Linking, Platform, Text as RNText, TextInput as RNTextInput } from "react-native";
import { useFonts } from "expo-font";
import { StatusBar } from "expo-status-bar";
import { GestureHandlerRootView } from "react-native-gesture-handler";
import { SafeAreaProvider } from "react-native-safe-area-context";

import { router, SplashScreen, Stack, useNavigationContainerRef, usePathname } from "expo-router";
import { ThemeProvider, appFonts, font, useTheme } from "@/lib/theme";
import { useStackMotion } from "@/lib/pageMotion";
import { WalletProvider } from "@/lib/wallet";
import { NotifyHost } from "@/components/design/Notify";
import { enforceHardExpiry, enforceIdleTimeout, isSessionLocked, lockSession, lockIfAwayTooLong, markBackgrounded, isExternalActivityActive } from "@/lib/session";
import { getToken, getSessionGeneration } from "@/lib/secureStore";
import { FONT_WAIT_MS, splashReady } from "@/lib/boot";
import { reconcileCachedPin } from "@/lib/biometrics";
import { rememberWhatsAppApprovalUrl } from "@/lib/pendingApproval";
import { subscribeToNotificationOpens, takePendingNotificationOpen } from "@/lib/notifications";
import { protectAppSwitcher } from "@/lib/screenCapture";

// Default every Text/TextInput to Figtree so nothing can fall back to the
// platform font. An explicit fontFamily on a component still wins, since the
// component's own style is merged after this default. On Android we also drop
// the extra font padding the OS adds above/below glyphs — gives noticeably
// crisper baseline alignment matching iOS.
const textBase: { fontFamily: string; includeFontPadding?: boolean } = { fontFamily: font.medium };
if (Platform.OS === 'android') textBase.includeFontPadding = false;
const TextAny = RNText as any;
const InputAny = RNTextInput as any;
TextAny.defaultProps = TextAny.defaultProps || {};
TextAny.defaultProps.style = [textBase, TextAny.defaultProps.style];
InputAny.defaultProps = InputAny.defaultProps || {};
InputAny.defaultProps.style = [textBase, InputAny.defaultProps.style];

// Prevent the splash screen from auto-hiding before asset loading is complete.
SplashScreen.preventAutoHideAsync().catch(() => {});

// Signed-out screens. A locked or expired session left on the device by an
// earlier account must not bounce someone off these while they create an
// account or reset a password: none of them shows account data, and each
// ends in a sign-in that replaces the old session.
const OPEN_WITHOUT_SESSION = new Set(['/signin', '/newdevice', '/register', '/otp', '/forgotpassword', '/resetpassword']);

const RootStack = () => {
  const { theme, c } = useTheme();
  const motion = useStackMotion();
  return (
    <>
      <StatusBar style={theme === "dark" ? "light" : "dark"} />
      <Stack screenOptions={{ headerShown: false, contentStyle: { backgroundColor: c.bg }, ...motion }}>
        <Stack.Screen name="index" />
        <Stack.Screen name="(auth)" />
        <Stack.Screen name="(homepage)" />
        <Stack.Screen name="(servicesscreen)" />
      </Stack>
    </>
  );
};

const RootLayout = () => {
  // The whole app uses Figtree (see lib/theme `font`). Only these are loaded.
  const [fontsLoaded, error] = useFonts(appFonts);

  const [fontWaitOver, setFontWaitOver] = useState(false);
  const ready = splashReady(fontsLoaded, error, fontWaitOver);
  // Only readiness is needed here. Subscribing to the whole root state together
  // with usePathname can repeatedly invalidate Expo Router's snapshot while a
  // newly mounted nested navigator still has unhydrated parent state.
  const navigation = useNavigationContainerRef();
  const pathname = usePathname();

  useEffect(() => {
    const timer = setTimeout(() => setFontWaitOver(true), FONT_WAIT_MS);
    return () => clearTimeout(timer);
  }, []);
  useEffect(() => {
    if (ready) SplashScreen.hideAsync().catch(() => {});
  }, [ready]);
  useEffect(() => {
    reconcileCachedPin().catch(() => {});
    protectAppSwitcher();
    Linking.getInitialURL().then(rememberWhatsAppApprovalUrl).catch(() => {});
    const subscription = Linking.addEventListener('url', ({ url }) => {
      rememberWhatsAppApprovalUrl(url).catch(() => {});
    });
    return () => subscription.remove();
  }, []);

  useEffect(() => {
    if (!ready) return;
    let active = true;
    let pending = false;
    let opening = false;
    let mustUnlock = false;
    const openNotification = async () => {
      if (!active || !pending || opening || !navigation.isReady()) return;
      opening = true;
      const generation = getSessionGeneration();
      try {
        await enforceHardExpiry();
        await lockIfAwayTooLong();
        await enforceIdleTimeout();
        const token = await getToken();
        // A killed app must authenticate on reopen even if its previous idle
        // stamp is recent. A notification cannot bypass the normal entry gate.
        if (token && mustUnlock && generation === getSessionGeneration()) await lockSession();
        mustUnlock = false;
        const locked = await isSessionLocked();
        if (!active) return;
        if (generation !== getSessionGeneration()) {
          // Expiry/account replacement must pass through sign-in; retain the
          // marker so the authenticated account can open its own activity.
          pending = false;
          router.replace('/signin');
          return;
        }
        pending = false;
        if (!token || locked) {
          router.replace('/signin');
        } else if (await takePendingNotificationOpen() && active && generation === getSessionGeneration()) {
          router.replace('/notifications');
        }
      } catch {
        // Keep the persisted destination for sign-in to resume safely.
        if (active) { pending = false; router.replace('/signin'); }
      } finally { opening = false; }
    };
    const unsubscribe = subscribeToNotificationOpens((coldStart) => {
      pending = true;
      mustUnlock = mustUnlock || coldStart === true;
      void openNotification();
    });
    const unsubscribeNavigation = navigation.addListener('state', () => { void openNotification(); });
    return () => { active = false; unsubscribe(); unsubscribeNavigation(); };
  }, [ready, navigation]);

  // Inactivity timeout: lock a session idle past the limit and bounce to the
  // sign-in / unlock screen. Checked on launch, whenever the app returns to the
  // foreground, and on a short repeating timer so it also fires while the app
  // stays open and idle. Active use keeps the stamp fresh via authenticated API
  // calls, so the timer only trips after a real stretch of inactivity.
  useEffect(() => {
    if (!ready) return;
    let active = true;
    let checking = false;
    // App lock: re-opening the app (or returning from background) requires a
    // biometric/password unlock — not just after the idle timeout. The token
    // survives the lock so unlock is instant; a full sign-out clears it.
    const check = async () => {
      if (!active || !navigation.isReady() || checking || isExternalActivityActive()) return;
      checking = true;
      const generation = getSessionGeneration();
      const current = () => active && generation === getSessionGeneration();
      try {
        const expired = await enforceHardExpiry();
        if (!active) return;
        if (expired) {
          // Expiry itself advances the generation. Redirect only while that
          // cleared session remains empty; a newer login owns its navigation.
          const expiredGeneration = getSessionGeneration();
          const token = await getToken();
          if (active && expiredGeneration === getSessionGeneration() && !token && !OPEN_WITHOUT_SESSION.has(pathname)) router.replace('/signin');
          return;
        }
        if (!current()) return;
        await lockIfAwayTooLong();
        if (!current()) return;
        await enforceIdleTimeout();
        if (!current()) return;
        const locked = await isSessionLocked();
        if (current() && locked && !OPEN_WITHOUT_SESSION.has(pathname)) router.replace('/signin');
      } catch {
        if (current() && !OPEN_WITHOUT_SESSION.has(pathname)) router.replace('/signin');
      } finally { checking = false; }
    };
    // The stack may become ready after this effect. Observe readiness without
    // feeding each nested navigation-state object back into the root render.
    const unsubscribeNavigation = navigation.addListener('state', check);
    check();
    const sub = AppState.addEventListener("change", (s) => {
      if (s === "background") {
        // Stamp the time we left so we can re-lock on return ONLY if the user
        // was away at least a minute. Skip while an in-app picker/camera is up,
        // so uploading a photo never bounces to the unlock screen.
        if (isExternalActivityActive()) return;
        const generation = getSessionGeneration();
        getToken().then(async (t) => { if (active && t && generation === getSessionGeneration()) await markBackgrounded(); }).catch(() => {});
      } else if (s === "active") {
        check();
      }
    });
    const timer = setInterval(check, 30 * 1000);
    return () => {
      active = false;
      sub.remove();
      unsubscribeNavigation();
      clearInterval(timer);
    };
  }, [ready, navigation, pathname]);

  if (!ready) {
    return null;
  }

  return (
    <GestureHandlerRootView style={{ flex: 1 }}>
      <SafeAreaProvider>
        <ThemeProvider>
          {/* Wallet state lives at the root so it is shared across BOTH the
              (homepage) tabs and the (servicesscreen) flows. A purchase/transfer
              screen calling reload() updates the same balance Home/Wallet render —
              previously the provider only wrapped the tabs, so service screens got
              a no-op default context and the balance never refreshed. */}
          <WalletProvider key={getSessionGeneration()}>
            <RootStack />
            {/* Branded success/error popups, overlaid above all routes. */}
            <NotifyHost />
          </WalletProvider>
        </ThemeProvider>
      </SafeAreaProvider>
    </GestureHandlerRootView>
  );
};

export default RootLayout;

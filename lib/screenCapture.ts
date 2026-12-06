import { useEffect, useId } from 'react';
import { Platform } from 'react-native';
import * as ScreenCapture from 'expo-screen-capture';

/**
 * Keep PIN entry out of screenshots and screen recordings without blocking the
 * rest of the app. Receipt JPEG export uses an in-app view capture, so a global
 * screen-capture ban also prevented the app from creating its own receipt file.
 */
/**
 * Blur the iOS app-switcher snapshot. iOS takes it as the app goes inactive,
 * which can be before the AuthGuard's own cover has drawn, so a balance could
 * still show in the switcher. Called once at launch. iOS only: the native
 * module has no Android version (Android hides Recents only via FLAG_SECURE).
 */
export function protectAppSwitcher(): void {
  if (Platform.OS !== 'ios') return;
  ScreenCapture.enableAppSwitcherProtectionAsync().catch(() => {});
}

export const usePinScreenProtection = (active = true): void => {
  // Expo tracks active protections by key. A unique key per mounted PIN surface
  // means closing one sheet cannot re-enable capture while another PIN surface
  // is still visible (for example during a route/sheet transition).
  const protectionKey = `zitch-pin-${useId()}`;
  useEffect(() => {
    if (!active || Platform.OS === 'web') return;

    ScreenCapture.preventScreenCaptureAsync(protectionKey).catch(() => {});
    return () => {
      ScreenCapture.allowScreenCaptureAsync(protectionKey).catch(() => {});
    };
  }, [active, protectionKey]);
};

import { Platform } from 'react-native';
import AsyncStorage from '@react-native-async-storage/async-storage';
import Constants from 'expo-constants';
import * as Device from 'expo-device';
import * as Notifications from 'expo-notifications';
import { apiJson } from '@/lib/api';
import { getSessionGeneration, getToken } from '@/lib/secureStore';

const CHANNEL_ID = 'transactions';
const TOKEN_KEY = 'z-expo-push-token';
const PENDING_OPEN_KEY = 'z-pending-notification-open';
const HANDLED_KEY = 'z-handled-notification-opens';
const HANDLED_MAX = 20;
const handledThisRun = new Set<string>();
let handlerConfigured = false;

export type PushAvailability = 'available' | 'unavailable' | 'not-configured';
export type PushRegistration = 'registered' | 'denied' | 'unavailable' | 'not-configured' | 'failed';

function pushProjectId(): string | undefined {
  return Constants.expoConfig?.extra?.eas?.projectId ?? Constants.easConfig?.projectId;
}

/** Known build prerequisites only; this does not test FCM/APNs delivery. */
export function getPushAvailability(): PushAvailability {
  if (!['android', 'ios'].includes(Platform.OS) || !Device.isDevice) return 'unavailable';
  if (!pushProjectId()) return 'not-configured';
  if (Platform.OS === 'android' && Constants.expoConfig?.extra?.push?.androidConfigured !== true) {
    return 'not-configured';
  }
  return 'available';
}

/** Show notifications even while the app is in the foreground. */
export function configureNotificationPresentation(): void {
  if (Platform.OS === 'web' || handlerConfigured) return;
  handlerConfigured = true;
  Notifications.setNotificationHandler({
    handleNotification: async () => ({
      shouldShowAlert: true,
      shouldShowBanner: true,
      shouldShowList: true,
      shouldPlaySound: true,
      shouldSetBadge: false,
    }),
  });
}

/** Register an already-authorised install, or (during completed signup) ask for
 * permission first. Android requires a channel before its permission prompt. */
export async function registerForPushNotifications(
  requestPermission = false,
): Promise<PushRegistration> {
  const availability = getPushAvailability();
  if (availability !== 'available') return availability;
  const generation = getSessionGeneration();
  configureNotificationPresentation();
  try {
    if (!(await getToken()) || generation !== getSessionGeneration()) return 'failed';
    if (Platform.OS === 'android') {
      await Notifications.setNotificationChannelAsync(CHANNEL_ID, {
        name: 'Transaction alerts',
        description: 'Money in, transfers, and bill-payment updates',
        importance: Notifications.AndroidImportance.HIGH,
        sound: 'default',
        vibrationPattern: [0, 250, 180, 250],
      });
    }

    let permission = await Notifications.getPermissionsAsync();
    if (permission.status !== 'granted' && requestPermission) {
      permission = await Notifications.requestPermissionsAsync();
    }
    if (permission.status !== 'granted') return 'denied';

    const projectId = pushProjectId();
    if (!projectId) return 'failed';
    const token = (await Notifications.getExpoPushTokenAsync({ projectId })).data;
    // The native permission/token request may outlive signout or an account
    // switch. Only the session that started it may bind this installation.
    if (generation !== getSessionGeneration()) return 'failed';
    const result = await apiJson('/api/push/register/', {
      token,
      platform: Platform.OS,
    });
    // This endpoint returns a successful HTTP response with a message, without
    // a `success` property. Respect an explicit failure but don't report an
    // already-registered device as failed because that optional field is absent.
    if (generation !== getSessionGeneration() || result?.success === false || result?._httpOk !== true) return 'failed';
    await AsyncStorage.setItem(TOKEN_KEY, token);
    return 'registered';
  } catch {
    return 'failed';
  }
}

/** True the first time a notification's tap is seen on this install. */
async function claimNotificationOpen(id: string): Promise<boolean> {
  if (handledThisRun.has(id)) return false;
  handledThisRun.add(id);
  try {
    const stored: unknown = JSON.parse((await AsyncStorage.getItem(HANDLED_KEY)) || '[]');
    const handled = Array.isArray(stored) ? stored.filter((x) => typeof x === 'string') : [];
    if (handled.includes(id)) return false;
    await AsyncStorage.setItem(HANDLED_KEY, JSON.stringify([id, ...handled].slice(0, HANDLED_MAX)));
  } catch { /* unreadable history must not swallow a real tap */ }
  return true;
}

/**
 * Route both warm-app and cold-start notification taps through one callback.
 *
 * On Android the native module reports a "tap" for any launch intent that
 * carries extras. Some launchers add extras to every launch, and Android also
 * replays the intent of an old tap whenever it recreates the activity, so
 * opening the app normally kept landing on Notifications. A real tap has a
 * message id; each id opens Notifications once.
 */
export function subscribeToNotificationOpens(onOpen: (coldStart?: boolean) => void): () => void {
  if (Platform.OS === 'web') return () => {};
  let active = true;
  const open = async (response: Notifications.NotificationResponse, coldStart: boolean) => {
    const id = response?.notification?.request?.identifier;
    if (!active || !id || !(await claimNotificationOpen(id)) || !active) return;
    // Persist before routing: a cold-start guard may immediately consume this
    // marker, so racing a fire-and-forget write can reopen it a second time.
    await AsyncStorage.setItem(PENDING_OPEN_KEY, Date.now().toString()).catch(() => {});
    if (active) onOpen(coldStart);
  };
  // Read the launch tap before listening, so a tap that started the app is
  // always the cold-start one even if the listener reports it again.
  try {
    const last = Notifications.getLastNotificationResponse();
    if (last) {
      Notifications.clearLastNotificationResponse();
      void open(last, true);
    }
  } catch { /* native module unavailable */ }
  const sub = Notifications.addNotificationResponseReceivedListener((response) => { void open(response, false); });
  return () => { active = false; sub.remove(); };
}

export async function takePendingNotificationOpen(): Promise<boolean> {
  const raw = await AsyncStorage.getItem(PENDING_OPEN_KEY);
  await AsyncStorage.removeItem(PENDING_OPEN_KEY);
  const at = Number(raw);
  const age = Date.now() - at;
  return raw !== null && Number.isFinite(at) && age >= 0 && age < 10 * 60 * 1000;
}

export async function clearPendingNotificationOpen(): Promise<void> {
  await AsyncStorage.removeItem(PENDING_OPEN_KEY);
}

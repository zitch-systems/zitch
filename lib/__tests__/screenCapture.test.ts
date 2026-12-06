import { Platform } from 'react-native';
import * as ScreenCapture from 'expo-screen-capture';
import { protectAppSwitcher } from '@/lib/screenCapture';

jest.mock('expo-screen-capture', () => ({
  enableAppSwitcherProtectionAsync: jest.fn(async () => {}),
  preventScreenCaptureAsync: jest.fn(async () => {}),
  allowScreenCaptureAsync: jest.fn(async () => {}),
}));

const originalOS = Platform.OS;
const setOS = (os: typeof Platform.OS) => Object.defineProperty(Platform, 'OS', { configurable: true, get: () => os });

afterEach(() => {
  setOS(originalOS);
  jest.clearAllMocks();
});

it('blurs the iOS app-switcher snapshot', () => {
  setOS('ios');
  protectAppSwitcher();
  expect(ScreenCapture.enableAppSwitcherProtectionAsync).toHaveBeenCalledTimes(1);
});

it('does not call the iOS-only API elsewhere', () => {
  setOS('android');
  protectAppSwitcher();
  setOS('web');
  protectAppSwitcher();
  expect(ScreenCapture.enableAppSwitcherProtectionAsync).not.toHaveBeenCalled();
});

it('never lets a missing native module break launch', async () => {
  setOS('ios');
  (ScreenCapture.enableAppSwitcherProtectionAsync as jest.Mock).mockRejectedValueOnce(new Error('unavailable'));
  expect(() => protectAppSwitcher()).not.toThrow();
  await Promise.resolve();
});

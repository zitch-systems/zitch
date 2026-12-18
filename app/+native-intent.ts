import { filterSystemPath } from '@/lib/deepLinks';

/**
 * Expo Router calls this for every link that reaches the app from outside it,
 * both the one that started the app and those that arrive while it is open,
 * before it turns the link into a screen. See lib/deepLinks for what is let
 * through and why. This file is not a screen.
 */
export function redirectSystemPath({ path, initial }: { path: string; initial: boolean }): string {
  return filterSystemPath(path, initial, __DEV__);
}

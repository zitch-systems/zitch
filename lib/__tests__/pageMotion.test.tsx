import { readdirSync } from 'fs';
import { join } from 'path';
import React from 'react';
import { AccessibilityInfo, Animated } from 'react-native';
import renderer, { act } from 'react-test-renderer';
import AuthLayout from '@/app/(auth)/_layout';
import HomeLayout from '@/app/(homepage)/_layout';
import ServicesLayout from '@/app/(servicesscreen)/_layout';
import { BANKING_TABS } from '@/components/navigation/bankingTabs';
import { DRIFT, SLIDE_MS, TAB_FADE_MS, TAB_PAGES, slideScene } from '@/lib/pageMotion';

type Options = Record<string, any>;
let mockStack: Options = {};
let mockTabs: Options = {};
let mockScreens: { name: string; options?: Options }[] = [];

jest.mock('expo-router', () => {
  const R = jest.requireActual<typeof import('react')>('react');
  const Stack = ({ screenOptions }: any) => { mockStack = screenOptions; return null; };
  Stack.Screen = () => null;
  const Tabs = ({ screenOptions, children }: any) => {
    mockTabs = screenOptions;
    mockScreens = R.Children.toArray(children).map((child: any) => child.props);
    return null;
  };
  Tabs.Screen = () => null;
  return { Stack, Tabs };
});
jest.mock('@/components/AuthGuard', () => ({ __esModule: true, default: ({ children }: any) => children }));
jest.mock('@/components/design/BottomNav', () => ({ __esModule: true, default: () => null }));
jest.mock('@/components/design/Sidebar', () => ({ __esModule: true, default: () => null }));
jest.mock('@/lib/device', () => ({ useIsWide: () => false, useRailWidth: () => 0 }));
jest.mock('@/lib/theme', () => ({ useTheme: () => ({ c: { bg: '#fff' } }) }));

const show = async (Layout: React.ComponentType, reduceMotion = false) => {
  jest.spyOn(AccessibilityInfo, 'isReduceMotionEnabled').mockResolvedValue(reduceMotion);
  jest.spyOn(AccessibilityInfo, 'addEventListener').mockReturnValue({ remove: () => {} } as any);
  let tree: renderer.ReactTestRenderer;
  await act(async () => { tree = renderer.create(<Layout />); });
  act(() => tree.unmount());
};
afterEach(() => jest.restoreAllMocks());

it.each([['sign-in', AuthLayout], ['services', ServicesLayout]])('slides between %s pages', async (_name, Layout) => {
  await show(Layout);
  expect(mockStack.animation).toBe('ios_from_right');
  await show(Layout, true);
  expect(mockStack.animation).toBe('none');
});

it('fades the four tabs and slides every other page in the tab navigator', async () => {
  await show(HomeLayout);
  expect(mockTabs).toMatchObject({ animation: 'fade', transitionSpec: { config: { duration: TAB_FADE_MS } } });
  const pages = mockScreens.filter((s) => s.options?.sceneStyleInterpolator);
  expect(pages.map((s) => s.name)).toEqual([...TAB_PAGES]);
  pages.forEach((s) => expect(s.options).toMatchObject({ href: null, transitionSpec: { config: { duration: SLIDE_MS } } }));
});

it('declares the pages after the tabs, so they always enter from the right', async () => {
  await show(HomeLayout);
  expect(mockScreens.map((s) => s.name)).toEqual([...BANKING_TABS.map((t) => t.name), ...TAB_PAGES]);
});

it('covers every screen file in the tab navigator', () => {
  const files = readdirSync(join(__dirname, '../../app/(homepage)'))
    .filter((f) => f.endsWith('.tsx') && f !== '_layout.tsx').map((f) => f.replace('.tsx', ''));
  expect(files.sort()).toEqual([...BANKING_TABS.map((t) => t.name), ...TAB_PAGES].sort());
});

it('does not move anything in the tab navigator with Reduce Motion on', async () => {
  await show(HomeLayout, true);
  expect(mockTabs.animation).toBe('none');
  expect(mockTabs.transitionSpec).toBeUndefined();
  mockScreens.slice(4).forEach((s) => expect(s.options).toEqual({ href: null, animation: 'none' }));
});

it.each([
  ['waiting on the right', 1, 400, 1],
  ['in view', 0, 0, 1],
  ['left behind', -1, -400 * DRIFT, 0],
])('places a page %s', (_name, progress, x, opacity) => {
  const { sceneStyle } = slideScene(400)({ current: { progress: new Animated.Value(progress) } });
  expect((sceneStyle.transform[0].translateX as any).__getValue()).toBe(x);
  expect((sceneStyle.opacity as any).__getValue()).toBe(opacity);
});

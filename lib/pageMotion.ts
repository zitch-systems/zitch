import { useMemo } from 'react';
import { Animated, Easing, useWindowDimensions } from 'react-native';
import { useReduceMotion } from '@/components/design/Skeleton';

/**
 * How pages change, app-wide: the "Quick slide" (chosen 23 Dec 2026).
 *
 * A new page slides in from the right while the old one drifts back a little,
 * and Back plays it in reverse. The bottom tabs swap with a quick fade. With the
 * phone's Reduce Motion setting on, pages change with no movement.
 */
export const SLIDE_MS = 200;
export const TAB_FADE_MS = 150;
/** How far the page underneath drifts, as a share of the screen width. */
export const DRIFT = 0.3;

/**
 * Pages that live in the tab navigator (so the dock stays put) but are opened
 * like any other page. They slide; the four real tabs fade. They must be declared
 * AFTER the real tabs: a screen enters from the right only when it comes later.
 */
export const TAB_PAGES = ['convert', 'loan', 'history', 'analysis', 'notifications', 'txndetail'] as const;

/** Options for every Stack. 'ios_from_right' is the 200 ms slide on Android; on
 * iOS it resolves to Apple's own push, which keeps swipe-back. */
export const useStackMotion = () => {
  const reduce = useReduceMotion();
  return { animation: reduce ? 'none' : 'ios_from_right' } as const;
};

type SceneProps = { current: { progress: Animated.Value } };

/** Progress is 0 in view, 1 waiting on the right, -1 left behind. The screen in
 * view is always drawn on top, so one coming BACK has to fade in as it returns or
 * it would cover the page that is still sliding away. */
export const slideScene = (width: number) => ({ current: { progress } }: SceneProps) => ({
  sceneStyle: {
    opacity: progress.interpolate({ inputRange: [-1, 0, 1], outputRange: [0, 1, 1] }),
    transform: [{
      translateX: progress.interpolate({ inputRange: [-1, 0, 1], outputRange: [-DRIFT * width, 0, width] }),
    }],
  },
});

export const useTabMotion = () => {
  const reduce = useReduceMotion();
  const { width } = useWindowDimensions();
  return useMemo(() => {
    if (reduce) return { tab: { animation: 'none' as const }, page: { animation: 'none' as const } };
    return {
      tab: {
        animation: 'fade' as const,
        transitionSpec: { animation: 'timing' as const, config: { duration: TAB_FADE_MS, easing: Easing.linear } },
      },
      page: {
        // The preset is only a name here; the two options below replace it.
        animation: 'shift' as const,
        // Same curve as Android's accelerate_decelerate, to match the stacks.
        transitionSpec: { animation: 'timing' as const, config: { duration: SLIDE_MS, easing: Easing.inOut(Easing.sin) } },
        sceneStyleInterpolator: slideScene(width),
      },
    };
  }, [reduce, width]);
};

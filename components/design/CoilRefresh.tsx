import React, { useMemo, useRef, useState } from 'react';
import { Animated, RefreshControl, View, type NativeScrollEvent, type NativeSyntheticEvent, type ScrollViewProps } from 'react-native';
import { Gesture, GestureDetector } from 'react-native-gesture-handler';
import { ZCoil } from '@/components/design/Loading';
import { PullCoil, SIDEWAYS, SLOP, startsPull, TopPart, usePull } from '@/components/design/coilPull';

export type CoilRefreshProps = ScrollViewProps & {
  refreshing: boolean;
  onRefresh: () => void;
  children: React.ReactNode;
  /** The still part above the scroll (Home's greeting, balance and quick actions;
   *  Wallet's title and card). A downward drag on it refreshes too (17 Nov 2026). */
  top?: React.ReactNode;
};

/** How far the content is pulled, in points, before the coil is fully in. */
export const COIL_FULL = 72;

/**
 * Pull to refresh with the Zitch coil, iOS. (Android and the web have their own
 * files: CoilRefresh.android.tsx and CoilRefresh.web.tsx.)
 *
 * On the scrolling part iOS keeps the system's own pull: the scroll view bounces,
 * UIRefreshControl decides when it has been pulled far enough and holds the gap
 * while it loads. Only its spinner is hidden; the coil sits in that gap instead.
 * Scrolling is exactly the system's.
 *
 * The still part at the top never scrolls, so the system has no pull there. A
 * downward drag on it (17 Nov 2026: "dragging down … should reload the page")
 * moves the scrolling part down the same way and refreshes on letting go past
 * the trigger. A tap or a sideways or upward move there is left alone.
 */
export const CoilRefreshScrollView = ({ refreshing, onRefresh, children, onScroll, top, ...scroll }: CoilRefreshProps) => {
  const [offset] = useState(() => new Animated.Value(0));
  const [pulling, setPulling] = useState(false);
  const pullingNow = useRef(false);
  const p = usePull(refreshing, onRefresh);
  const startY = useRef(0);

  const pullingTop = useRef(false);

  // Started by the gesture library once the finger has gone SLOP down; going up
  // or sideways first gives the touch up. (A manually activated gesture, as this
  // was until 5 Dec 2026, never starts on a phone when its callbacks run on the
  // JS thread: see CoilRefresh.android.tsx.)
  const topPan = useMemo(() => Gesture.Pan()
    .withTestId('coil-pull-top')
    .runOnJS(true)
    .activeOffsetY(SLOP)
    .failOffsetY(-SLOP)
    .failOffsetX([-SIDEWAYS, SIDEWAYS])
    .onBegin((e) => { startY.current = e.absoluteY; })
    .onStart(() => {
      pullingTop.current = startsPull({ onTop: true, scrollY: 0, busy: p.busy() || pullingNow.current });
      if (pullingTop.current) p.begin();
    })
    .onUpdate((e) => { if (pullingTop.current) p.move(e.absoluteY - startY.current); })
    .onEnd(() => { if (pullingTop.current) p.end(); })
    .onFinalize((_e, success) => {
      if (pullingTop.current && !success) p.cancel();
      pullingTop.current = false;
    }), []); // eslint-disable-line react-hooks/exhaustive-deps

  const track = (e: NativeSyntheticEvent<NativeScrollEvent>) => {
    const pulled = e.nativeEvent.contentOffset.y < -2;
    if (pulled !== pullingNow.current) { pullingNow.current = pulled; setPulling(pulled); }
    onScroll?.(e);
  };
  const opacity = offset.interpolate({ inputRange: [-COIL_FULL + 16, -16, 0], outputRange: [1, 0.2, 0], extrapolate: 'clamp' });
  const scale = offset.interpolate({ inputRange: [-COIL_FULL - 8, -16, 0], outputRange: [1, 0.6, 0.6], extrapolate: 'clamp' });

  return (
    <View style={{ flex: 1 }}>
      {/* A pull from the still top slides the whole screen, coil at the very top (5 Dec 2026). */}
      {p.coil ? <PullCoil pull={p.pull} /> : null}
      {top ? <GestureDetector gesture={topPan}><Animated.View collapsable={false} style={{ transform: [{ translateY: p.pull }], zIndex: 1 }}><TopPart top={top} onHeight={() => {}} /></Animated.View></GestureDetector> : null}
      <View style={{ flex: 1 }}>
        {/* Behind the content: it shows in the gap the pull opens above it. */}
        {p.coil ? null : (pulling || refreshing) ? (
          <Animated.View pointerEvents="none" accessibilityElementsHidden importantForAccessibility="no-hide-descendants"
            style={{ position: 'absolute', top: 12, left: 0, right: 0, alignItems: 'center', opacity, transform: [{ scale }] }}>
            <ZCoil height={46} box={38} />
          </Animated.View>
        ) : null}
        <Animated.View style={{ flex: 1, transform: [{ translateY: p.pull }] }}>
          <Animated.ScrollView
            {...scroll}
            scrollEventThrottle={16}
            onScroll={Animated.event([{ nativeEvent: { contentOffset: { y: offset } } }], { useNativeDriver: true, listener: track })}
            refreshControl={
              // The system's pull and timing, without its spinner: the coil is the indicator.
              // While the still part's pull holds the gap, the system's stays out of it.
              <RefreshControl refreshing={refreshing && !p.coil} onRefresh={onRefresh} tintColor="transparent"
                colors={['transparent']} progressBackgroundColor="transparent" accessibilityLabel={refreshing ? 'Refreshing' : undefined} />
            }
          >
            {children}
          </Animated.ScrollView>
        </Animated.View>
      </View>
    </View>
  );
};

export default CoilRefreshScrollView;

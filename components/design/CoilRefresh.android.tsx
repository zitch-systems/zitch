import React, { useMemo, useRef } from 'react';
import { Animated, ScrollView, View, type NativeScrollEvent, type NativeSyntheticEvent } from 'react-native';
import { Gesture, GestureDetector } from 'react-native-gesture-handler';
import type { CoilRefreshProps } from '@/components/design/CoilRefresh';
import { PullCoil, SIDEWAYS, SLOP, startsPull, TopPart, usePull } from '@/components/design/coilPull';

export { HOLD, PULL_MAX, TRIGGER } from '@/components/design/coilPull';

/**
 * Pull to refresh with the Zitch coil, Android.
 *
 * Android's scroll view does not bounce, so the pull is a pan gesture beside the
 * scroll, never instead of it. It covers the whole screen: the still part at the
 * top (`top`) and the scrolling part. On the still part any downward drag is a
 * pull; on the scrolling part only when the list is at its top as the drag
 * starts. A finger that moves up or sideways first, or a list that is not at the
 * top, leaves the touch to the scroll view untouched. The scrolling part slides down under the still part,
 * the coil grows in the gap, and past the trigger it turns there until the
 * screen has reloaded.
 */
export const CoilRefreshScrollView = ({ refreshing, onRefresh, children, onScroll, top, ...scroll }: CoilRefreshProps) => {
  const p = usePull(refreshing, onRefresh);
  const scrollY = useRef(0);
  const startY = useRef(0);
  const onTop = useRef(false);
  const topH = useRef(0);
  const hasTop = useRef(false);
  hasTop.current = !!top;
  const pulling = useRef(false);

  const native = useMemo(() => Gesture.Native(), []);
  // The gesture library decides when the drag starts: SLOP points down starts it,
  // and going up or sideways first gives the touch up for good. Whether that drag
  // is a pull is decided once, as it starts (startsPull).
  //
  // Until 5 Dec 2026 this was a manually activated gesture: the code called
  // manager.activate() from the touch callbacks. With runOnJS that call does
  // nothing on a phone (the library changes a gesture's state only from its UI
  // thread), so the pull never started on Android. Tests passed because the test
  // double starts the gesture itself.
  const pan = useMemo(() => Gesture.Pan()
    .withTestId('coil-pull')
    .runOnJS(true)
    .activeOffsetY(SLOP)
    .failOffsetY(-SLOP)
    .failOffsetX([-SIDEWAYS, SIDEWAYS])
    .onBegin((e) => {
      startY.current = e.absoluteY;
      // `y` is relative to this view, whose first child is the still part.
      onTop.current = hasTop.current && e.y < topH.current;
    })
    .onStart(() => {
      pulling.current = startsPull({ onTop: onTop.current, scrollY: scrollY.current, busy: p.busy() });
      if (pulling.current) p.begin();
    })
    // Measured from where the finger went down, whatever the platform does to
    // the gesture's own translation when it starts.
    .onUpdate((e) => { if (pulling.current) p.move(e.absoluteY - startY.current); })
    .onEnd(() => { if (pulling.current) p.end(); })
    .onFinalize((_e, success) => {
      if (pulling.current && !success) p.cancel();
      pulling.current = false;
    })
    .simultaneousWithExternalGesture(native), [native]); // eslint-disable-line react-hooks/exhaustive-deps

  const track = (e: NativeSyntheticEvent<NativeScrollEvent>) => {
    scrollY.current = e.nativeEvent.contentOffset.y;
    onScroll?.(e);
  };

  return (
    <GestureDetector gesture={pan}>
      <View style={{ flex: 1 }} collapsable={false}>
        {/* The whole screen slides down, the still top with it, and the coil
            shows in the gap at the very top (5 Dec 2026: it used to open
            between the still top and the list, mid-screen). */}
        {p.coil ? <PullCoil pull={p.pull} /> : null}
        <Animated.View style={{ flex: 1, transform: [{ translateY: p.pull }] }}>
          <TopPart top={top} onHeight={(h) => { topH.current = h; }} />
          <View style={{ flex: 1 }}>
            <GestureDetector gesture={native}>
              <ScrollView {...scroll} scrollEventThrottle={16} onScroll={track}
                // The pull is the coil's: no stretch at the top on top of it.
                overScrollMode="never">
                {children}
              </ScrollView>
            </GestureDetector>
          </View>
        </Animated.View>
      </View>
    </GestureDetector>
  );
};

export default CoilRefreshScrollView;

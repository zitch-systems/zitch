import React from 'react';
import { ScrollView, Text, View } from 'react-native';
import renderer, { act } from 'react-test-renderer';
import 'react-native-gesture-handler/jestSetup';
import { fireGestureHandler, getByGestureTestId } from 'react-native-gesture-handler/jest-utils';
import { State } from 'react-native-gesture-handler';

// Android: the pull is a gesture beside the scroll. Let go past the trigger and it
// refreshes; a short pull springs back without refreshing.
jest.mock('@/components/design/Loading', () => ({ ZCoil: () => null }));
// eslint-disable-next-line @typescript-eslint/no-require-imports
const { CoilRefreshScrollView } = require('@/components/design/CoilRefresh.android');

/** A finger that goes down at `from` (points from the top of the view) and travels `dy` down. */
const pull = (dy: number, from = 300) => fireGestureHandler(getByGestureTestId('coil-pull'), [
  { state: State.BEGAN, y: from, absoluteY: from },
  { state: State.ACTIVE, y: from + 12, absoluteY: from + 12 },
  { state: State.ACTIVE, y: from + dy, absoluteY: from + dy },
  { state: State.END, y: from + dy, absoluteY: from + dy },
]);

const render = (onRefresh: () => void, top?: React.ReactNode) => {
  let tree!: renderer.ReactTestRenderer;
  act(() => { tree = renderer.create(<CoilRefreshScrollView refreshing={false} onRefresh={onRefresh} top={top}><Text>Pay a bill</Text></CoilRefreshScrollView>); });
  return tree;
};
const scrollTo = (tree: renderer.ReactTestRenderer, y: number) =>
  act(() => tree.root.findByType(ScrollView).props.onScroll({ nativeEvent: { contentOffset: { x: 0, y } } }));

it('refreshes after a long pull and not after a short one', () => {
  const onRefresh = jest.fn();
  const tree = render(onRefresh);
  act(() => { pull(40); });
  expect(onRefresh).not.toHaveBeenCalled();
  act(() => { pull(260); });
  expect(onRefresh).toHaveBeenCalledTimes(1);
  act(() => tree.unmount());
});

it('is started by the gesture library, never by a call from the touch callbacks', () => {
  // A manually activated gesture with JS-thread callbacks never starts on a
  // phone (5 Dec 2026): the library ignores activate() outside its UI thread,
  // while this test double would start it anyway. So pin the configuration.
  const tree = render(jest.fn());
  const { config, handlers } = getByGestureTestId('coil-pull') as unknown as {
    config: Record<string, unknown>; handlers: Record<string, unknown>;
  };
  expect(config.manualActivation).toBeFalsy();
  expect(config.activeOffsetYStart ?? config.activeOffsetYEnd).toBe(10);
  expect(config.failOffsetYStart ?? config.failOffsetYEnd).toBe(-10);
  expect(config.runOnJS).toBe(true);
  expect(handlers.onTouchesDown).toBeUndefined();
  expect(handlers.onTouchesMove).toBeUndefined();
  act(() => tree.unmount());
});

it('leaves a downward drag to the list when the list is not at its top', () => {
  const onRefresh = jest.fn();
  const tree = render(onRefresh);
  scrollTo(tree, 240);
  act(() => { pull(260); });
  expect(onRefresh).not.toHaveBeenCalled();
  expect(tree.root.findAll((n) => n.props.testID === 'pull-coil')).toHaveLength(0);
  scrollTo(tree, 0);
  act(() => { pull(260); });
  expect(onRefresh).toHaveBeenCalledTimes(1);
  act(() => tree.unmount());
});

it('refreshes from the still part at the top even when the list is scrolled', () => {
  const onRefresh = jest.fn();
  const tree = render(onRefresh, <Text>Balance</Text>);
  const topPart = tree.root.findAll((n) => typeof n.props.onLayout === 'function' && n.type === View)[0];
  act(() => topPart.props.onLayout({ nativeEvent: { layout: { height: 220 } } }));
  scrollTo(tree, 240);
  act(() => { pull(260, 400); });      // on the list: scrolls, no refresh
  expect(onRefresh).not.toHaveBeenCalled();
  act(() => { pull(260, 80); });       // on the still part: refreshes
  expect(onRefresh).toHaveBeenCalledTimes(1);
  act(() => tree.unmount());
});

it('shows the coil while the finger is pulling', () => {
  const tree = render(jest.fn());
  act(() => {
    fireGestureHandler(getByGestureTestId('coil-pull'), [
      { state: State.BEGAN, y: 300, absoluteY: 300 },
      { state: State.ACTIVE, y: 312, absoluteY: 312 },
      { state: State.ACTIVE, y: 400, absoluteY: 400 },
    ]);
  });
  expect(tree.root.findAll((n) => n.props.testID === 'pull-coil').length).toBeGreaterThan(0);
  act(() => tree.unmount());
});

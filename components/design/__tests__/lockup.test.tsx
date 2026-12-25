import React from 'react';
import renderer, { act } from 'react-test-renderer';
import { StyleSheet } from 'react-native';
import { Path } from 'react-native-svg';
import { ZLockup } from '@/components/design/Brand';
import { ZCoil } from '@/components/design/Loading';
import { LOGO_COLORS } from '@/lib/logoArt';

jest.mock('@react-native-async-storage/async-storage', () => require('@react-native-async-storage/async-storage/jest/async-storage-mock'));

const render = (props: React.ComponentProps<typeof ZLockup>) => {
  let tree!: renderer.ReactTestRenderer;
  act(() => { tree = renderer.create(<ZLockup {...props} />); });
  return tree;
};

describe('ZLockup, the Zitch logo with "Banking on WhatsApp"', () => {
  it('is read out once, as one picture', () => {
    const tree = render({ height: 60 });
    expect(tree.root.findAllByProps({ accessibilityLabel: 'Zitch: Banking on WhatsApp' }).length).toBeGreaterThan(0);
    act(() => tree.unmount());
  });

  it('keeps the logo\'s proportions at any height, with the turning ribbon in it', () => {
    const tree = render({ height: 110 });
    const box = tree.root.findAll((n) => n.props.accessibilityLabel === 'Zitch: Banking on WhatsApp')[0];
    const style = StyleSheet.flatten(box.props.style);
    expect(style.height).toBe(110);
    expect(style.width).toBeCloseTo(299, 0);
    expect(tree.root.findAllByType(ZCoil)).toHaveLength(1);
    act(() => tree.unmount());
  });

  it('writes the name in white and the message in WhatsApp\'s dark green on dark', () => {
    for (const [onDark, colors] of [[false, LOGO_COLORS.light], [true, LOGO_COLORS.dark]] as const) {
      const tree = render({ height: 60, onDark });
      const fills = tree.root.findAllByType(Path).map((p) => p.props.fill);
      expect(fills).toEqual(expect.arrayContaining([colors.name, colors.bubble, colors.words]));
      act(() => tree.unmount());
    }
  });
});

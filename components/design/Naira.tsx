import React from 'react';
import { Text, TextProps } from 'react-native';

// The naira sign is drawn by the app's own fonts: the copies in assets/fonts
// carry a naira glyph built from each font's capital N (see
// scripts/build-naira-fonts.py), so it matches the digits beside it in weight,
// height and baseline on every phone. These helpers once switched the symbol
// to the system font, whose glyph differs by phone maker; they are now plain
// text and are kept so existing screens need no change.

export const Naira = ({ style, ...rest }: TextProps) => (
  <Text {...rest} style={style}>₦</Text>
);

type NTextProps = TextProps & { children?: React.ReactNode };

export const NText = ({ children, ...rest }: NTextProps) => <Text {...rest}>{children}</Text>;

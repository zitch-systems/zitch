import React, { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from 'react';
import AsyncStorage from '@react-native-async-storage/async-storage';
// The fonts are loaded from assets/fonts, not from @expo-google-fonts: those
// copies are the same files with one glyph added, the naira sign (U+20A6),
// which Manrope, Sora and DM Sans all lack. Without it every amount drew its
// symbol in the phone's fallback font, at a different weight, height and
// baseline from the digits. scripts/build-naira-fonts.py makes the copies.
// Home (design A) pairs Sora for headings and figures with DM Sans for text.
/* eslint-disable @typescript-eslint/no-require-imports */
const Manrope_400Regular = require('../assets/fonts/Manrope_400Regular.ttf');
const Manrope_500Medium = require('../assets/fonts/Manrope_500Medium.ttf');
const Manrope_600SemiBold = require('../assets/fonts/Manrope_600SemiBold.ttf');
const Manrope_700Bold = require('../assets/fonts/Manrope_700Bold.ttf');
const Manrope_800ExtraBold = require('../assets/fonts/Manrope_800ExtraBold.ttf');
const Sora_600SemiBold = require('../assets/fonts/Sora_600SemiBold.ttf');
const Sora_700Bold = require('../assets/fonts/Sora_700Bold.ttf');
const Sora_800ExtraBold = require('../assets/fonts/Sora_800ExtraBold.ttf');
const DMSans_400Regular = require('../assets/fonts/DMSans_400Regular.ttf');
const DMSans_500Medium = require('../assets/fonts/DMSans_500Medium.ttf');
const DMSans_600SemiBold = require('../assets/fonts/DMSans_600SemiBold.ttf');
const DMSans_700Bold = require('../assets/fonts/DMSans_700Bold.ttf');
/* eslint-enable @typescript-eslint/no-require-imports */

// ---- App font map (Manrope; loaded in app/_layout.tsx) ----
// The design system (tokens.css) specifies Manrope with a default body weight
// of 500 — see lib base text default in app/_layout.tsx.
export const appFonts = {
  Manrope_400Regular,
  Manrope_500Medium,
  Manrope_600SemiBold,
  Manrope_700Bold,
  Manrope_800ExtraBold,
  Sora_600SemiBold,
  Sora_700Bold,
  Sora_800ExtraBold,
  DMSans_400Regular,
  DMSans_500Medium,
  DMSans_600SemiBold,
  DMSans_700Bold,
};

// font-family by weight — RN needs the exact variant, not a numeric weight
export const font = {
  regular: 'Manrope_400Regular',
  medium: 'Manrope_500Medium',
  semibold: 'Manrope_600SemiBold',
  bold: 'Manrope_700Bold',
  extrabold: 'Manrope_800ExtraBold',
};

// Home design A: Sora (display) and DM Sans (body).
export const fontA = {
  displaySemi: 'Sora_600SemiBold',
  display: 'Sora_700Bold',
  displayX: 'Sora_800ExtraBold',
  body: 'DMSans_400Regular',
  bodyMed: 'DMSans_500Medium',
  bodySemi: 'DMSans_600SemiBold',
  bodyBold: 'DMSans_700Bold',
};

// ---- Brand ramp (from docs/design_handoff_zitch_revamp/assets/tokens.css) ----
export const palette = {
  teal50: '#E6F7F4',
  teal100: '#C2EDE7',
  teal200: '#8FDDD4',
  teal300: '#54C9BD',
  teal400: '#23B1A8',
  teal500: '#0FA295',
  teal600: '#00847B',
  teal700: '#066E66',
  teal800: '#0C5249',
  teal900: '#073A34',
  teal950: '#04221F',
  cyan: '#5CF5EB',
  cyanSoft: '#A9FBF4',
  ink: '#04201C',
  navy: '#02344A',
  lime: '#00B51D',
  amber: '#F5A623',
  red: '#FF3B3B',
  violet: '#7A5CFF',
  netMtn: '#FFCC00',
  netAirtel: '#E40000',
  netGlo: '#2BB24C',
  net9mobile: '#0A8A3D',
};

// ---- Semantic tokens per theme (the .z-light / .z-dark blocks) ----
export type ThemeTokens = {
  bg: string;
  bgGradient: [string, string, string];
  surface: string;
  surface2: string;
  surface3: string;
  line: string;
  ink1: string;
  ink2: string;
  ink3: string;
  inkOnBrand: string;
  brand: string;
  brandDeep: string;
  heroGradient: [string, string, string];
  tierGradient: [string, string, string];
  // shared palette passthrough
  cyan: string;
  lime: string;
  amber: string;
  red: string;
  violet: string;
};

export const light: ThemeTokens = {
  bg: '#EFF7F5',
  bgGradient: ['#DDF3EF', '#EFF7F5', '#F5FAF9'],
  surface: '#FFFFFF',
  surface2: '#F4F9F8',
  surface3: '#EAF3F1',
  line: '#E2EEEB',
  // Pure black for primary text on the light theme (review, 17 Nov 2026).
  ink1: '#000000',
  ink2: '#3C4F4C',
  ink3: '#526863',
  inkOnBrand: '#FFFFFF',
  brand: palette.teal700,
  brandDeep: palette.teal800,
  heroGradient: ['#0C5249', '#066E66', '#00847B'],
  tierGradient: ['#F6E4B4', '#EFD79B', '#E7C97E'],
  cyan: palette.cyan,
  lime: '#147D45',
  amber: '#9B5B00',
  red: '#C62828',
  violet: palette.violet,
};

export const dark: ThemeTokens = {
  bg: '#05201C',
  bgGradient: ['#0A3A33', '#06251F', '#041714'],
  surface: '#0B2A24',
  surface2: '#0F332C',
  surface3: '#143C34',
  line: '#1B463C',
  ink1: '#EAFBF7',
  ink2: '#A6C9C1',
  ink3: '#91B4AA',
  inkOnBrand: '#04221F',
  brand: palette.teal400,
  brandDeep: palette.teal600,
  heroGradient: ['#073A34', '#066E66', '#00847B'],
  tierGradient: ['#4A3C1C', '#5C4A22', '#6E5928'],
  cyan: palette.cyan,
  lime: '#4DD58B',
  amber: '#F6BF60',
  red: '#FF7D79',
  violet: palette.violet,
};

// Per-icon accent colours so each service/transaction reads as its own
// colourful tile instead of one flat brand tint. Keyed by ZIcon name; anything
// unlisted falls back to the brand colour so new icons still look intentional.
// Service tile colours below mirror the design v2 SVC_COLOR map exactly
// (docs/design_handoff_v2/README.md → "Design tokens" + tabs.jsx).
export const ICON_COLORS: Record<string, string> = {
  airtime: '#0FA295',
  data: '#2D7FF9',
  dice: '#F5A623',     // betting
  tv: '#7A5CFF',       // cable
  fixed: '#1EA05E',    // save
  water: '#0EA5E9',
  loan: '#E8590C',
  jamb: '#F5760A',     // exams
  bills: '#F59E0B',    // electricity
  send: '#0FA295',     // transfer
  withdraw: '#16A34A',
  insurance: '#16A34A',
  // Password in Security Center (17 Nov 2026): a teal tile like its neighbours, not a blank one.
  shield: '#0FA295',
  remita: '#2D7FF9',
  movie: '#D6336C',
  convert: '#0CA5B8',
  invite: '#7A5CFF',
  spark: '#00B51D',
  more: '#6E8B86',
  // List-row icons (profile, settings, savings, loan, cards screens).
  history: '#0FA295',
  chart: '#2D7FF9',
  card: '#7A5CFF',
  bank: '#0FA295',
  wallet: '#16A34A',
  lock: '#475569',
  help: '#2D7FF9',
  gift: '#FF4D8D',
  settings: '#64748B',
  user: '#2D7FF9',
  scan: '#7A5CFF',
  qr: '#7A5CFF',
  mail: '#FB8C00',
  chat: '#16A34A',
  search: '#64748B',
  ticket: '#F5A623',
  download: '#2D7FF9',
  share: '#0FA295',
  deposit: '#16A34A',
  save: '#1EA05E',
  phone: '#0FA295',
  faceid: '#7A5CFF',
  fingerprint: '#2D7FF9',
};

// A soft translucent tint of an accent (hex + alpha) that sits cleanly on both
// light and dark surfaces, so we don't need a separate colour per theme.
// ~14% tint in light (0x24/0xFF ≈ 14%), per the design's "own colour at ~14%".
export const iconTint = (hex: string, dark: boolean) => hex + (dark ? '33' : '24');

// ---- Radii ----
export const radius = { sm: 12, md: 18, lg: 24, xl: 30, pill: 999 };

type ThemeName = 'light' | 'dark';
type ThemeContextValue = {
  theme: ThemeName;
  c: ThemeTokens;
  setTheme: (t: ThemeName) => void;
  toggle: () => void;
};

const ThemeContext = createContext<ThemeContextValue>({
  theme: 'light',
  c: light,
  setTheme: () => {},
  toggle: () => {},
});

const STORAGE_KEY = 'z-theme';

export const ThemeProvider = ({ children }: { children: React.ReactNode }) => {
  const [theme, setThemeState] = useState<ThemeName>('light');
  const changedByUser = useRef(false);

  useEffect(() => {
    let active = true;
    AsyncStorage.getItem(STORAGE_KEY).then((v) => {
      if (active && !changedByUser.current && (v === 'light' || v === 'dark')) setThemeState(v);
    }).catch(() => {});
    return () => { active = false; };
  }, []);

  const setTheme = useCallback((t: ThemeName) => {
    changedByUser.current = true;
    setThemeState(t);
    void AsyncStorage.setItem(STORAGE_KEY, t).catch(() => {});
  }, []);
  const toggle = useCallback(() => setTheme(theme === 'dark' ? 'light' : 'dark'), [theme, setTheme]);

  const c = theme === 'dark' ? dark : light;
  const value = useMemo(() => ({ theme, c, setTheme, toggle }), [theme, c, setTheme, toggle]);

  return (
    <ThemeContext.Provider value={value}>
      {children}
    </ThemeContext.Provider>
  );
};

export const useTheme = () => useContext(ThemeContext);

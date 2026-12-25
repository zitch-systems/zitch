import React, { useEffect, useMemo, useState } from 'react';
import { View, Text, Animated, Easing, AccessibilityInfo, PixelRatio } from 'react-native';
import Svg, { Path } from 'react-native-svg';
import { useTheme, font } from '@/lib/theme';
import {
  LOGO_BUBBLE, LOGO_COLORS, LOGO_H, LOGO_NAME, LOGO_RIBBON, LOGO_TICKS, LOGO_W, LOGO_WORDS,
} from '@/lib/logoArt';

// Direct (relative) require so the sprite always resolves in the bundle,
// independent of path-alias handling — the loader's mark must never be missing.
//
// The sheet is baked from the website's canvas renderer
// (landing/assets/zitch-loader.v1.js) by scripts/bake-loader-sprite.cjs, so the
// app and the web play the very same animation. Re-run that script to change it;
// the constants below must match the ones at the top of the script.
const SPRITE = require('../../assets/images/zitch-loader-sprite.png');
const FRAMES = 84;      // one 2.8s beat at 30fps
const COLS = 12;
const ROWS = 7;
const FRAME_W = 210;    // px per cell in the sheet
const FRAME_H = 320;    // 3× the full-screen loader, so it stays sharp on 3× screens

/** One beat of the coil: wind up → one full turn → settle and rest on the Z.
 *  Matches the web loader's default, so the two are indistinguishable. */
const BEAT_MS = 2800;

// A stepped interpolation: the value holds on each frame and jumps to the next,
// so the sheet never slides visibly between cells. Built once for every loader.
const STEP_IN: number[] = [];
const STEP_COL: number[] = [];
const STEP_ROW: number[] = [];
for (let i = 0; i < FRAMES; i++) {
  STEP_IN.push(i / FRAMES, (i + 1) / FRAMES - 1e-6);
  STEP_COL.push(i % COLS, i % COLS);
  STEP_ROW.push(Math.floor(i / COLS), Math.floor(i / COLS));
}

/**
 * ZCoil — the Zitch "Z" as a ribbon wrapped round a cylinder: it winds up, makes
 * one full turn, then settles on the logo pose, squashing and stretching like a
 * spring as it goes. This is the branded loader from the design file, frame for
 * frame.
 *
 * It plays as a sprite sheet: ONE image inside a clipped box, moved a whole cell
 * at a time by two native-driver transforms. No per-frame JS and no stack of
 * animated views — an earlier coil built from 13 animated rectangles cost 39
 * interpolations per loader and was dropped for that reason; this one costs two,
 * and keeps running smoothly while the JS thread is busy (which is exactly when
 * a loader is on screen).
 *
 * `height` is the height of one cell. The ribbon itself fills roughly the middle
 * three-quarters of it; the rest is transparent padding that keeps neighbouring
 * frames from bleeding in. `box` is the square layout footprint: the cell is
 * centred on it and may overhang (only its transparent padding does).
 *
 * Honours the OS "reduce motion" setting: vestibular-sensitive users get the
 * still Z pose (frame 0) instead of a perpetual spin, and the surrounding label
 * still says what is happening.
 */
export const ZCoil = ({ height, box }: { height: number; box: number }) => {
  const [beat] = useState(() => new Animated.Value(0));
  const [reduceMotion, setReduceMotion] = useState(false);

  useEffect(() => {
    let alive = true;
    AccessibilityInfo.isReduceMotionEnabled()
      .then((on) => { if (alive) setReduceMotion(on); })
      .catch(() => { /* default to animating */ });
    const sub = AccessibilityInfo.addEventListener('reduceMotionChanged', setReduceMotion);
    return () => { alive = false; sub.remove(); };
  }, []);

  useEffect(() => {
    if (reduceMotion) return;
    // Reset first: a loop restarted after a motion-setting change would otherwise
    // resume from wherever the value was left, jumping the coil mid-turn.
    beat.setValue(0);
    const loop = Animated.loop(
      Animated.timing(beat, {
        toValue: 1, duration: BEAT_MS, easing: Easing.linear, useNativeDriver: true,
      }),
    );
    loop.start();
    return () => loop.stop();
  }, [beat, reduceMotion]);

  // Snap the cell to whole device pixels so every frame lands on the same pixel
  // grid — a fractional cell would make the coil shimmer by a sub-pixel per frame.
  const h = PixelRatio.roundToNearestPixel(height);
  const w = PixelRatio.roundToNearestPixel((height * FRAME_W) / FRAME_H);

  const transform = useMemo(
    () => [
      { translateX: beat.interpolate({ inputRange: STEP_IN, outputRange: STEP_COL.map((col) => -col * w), extrapolate: 'clamp' }) },
      { translateY: beat.interpolate({ inputRange: STEP_IN, outputRange: STEP_ROW.map((row) => -row * h), extrapolate: 'clamp' }) },
    ],
    [beat, w, h],
  );

  return (
    <View style={{ width: box, height: box }}>
      <View style={{ position: 'absolute', left: (box - w) / 2, top: (box - h) / 2, width: w, height: h, overflow: 'hidden' }}>
        <Animated.Image
          source={SPRITE}
          accessible={false}
          fadeDuration={0}
          resizeMode="stretch"
          style={{
            position: 'absolute',
            left: 0,
            top: 0,
            width: w * COLS,
            height: h * ROWS,
            transform: reduceMotion ? [] : transform,
          }}
        />
      </View>
    </View>
  );
};

// The ribbon inside a sprite cell at rest, in the sheet's pixels.
const REST = { x: 13, y: 45, h: 233 };

/**
 * The Zitch logo: the turning ribbon, "Zitch", and "Banking on WhatsApp" as a
 * sent message under it, as on the website. `height` is the whole logo's. It
 * follows the theme; `onDark` is for a screen that is dark in both.
 */
export const ZLockup = ({ height, onDark }: { height: number; onDark?: boolean }) => {
  const { theme } = useTheme();
  const k = height / LOGO_H;
  const width = LOGO_W * k;
  const colors = onDark || theme === 'dark' ? LOGO_COLORS.dark : LOGO_COLORS.light;
  const cell = (LOGO_RIBBON.h * k) / REST.h;    // one sheet pixel, on screen
  const cellW = FRAME_W * cell;
  const cellH = FRAME_H * cell;
  return (
    <View accessible accessibilityRole="image" accessibilityLabel="Zitch: Banking on WhatsApp" style={{ width, height }}>
      {/* ZCoil centres its cell in its box, so the box is placed by its middle. */}
      <View
        style={{
          position: 'absolute',
          left: LOGO_RIBBON.x * k - REST.x * cell + (cellW - cellH) / 2,
          top: LOGO_RIBBON.y * k - REST.y * cell,
        }}
      >
        <ZCoil height={cellH} box={cellH} />
      </View>
      <Svg width={width} height={height} viewBox={`0 0 ${LOGO_W} ${LOGO_H}`}>
        <Path d={LOGO_NAME} fill={colors.name} />
        <Path d={LOGO_BUBBLE} fill={colors.bubble} />
        <Path d={LOGO_WORDS} fill={colors.words} />
        <Path
          d={LOGO_TICKS.d}
          fill="none"
          stroke={colors.ticks}
          strokeWidth={LOGO_TICKS.width}
          strokeLinecap="round"
          strokeLinejoin="round"
          transform={`translate(${LOGO_TICKS.x} ${LOGO_TICKS.y}) scale(${LOGO_TICKS.scale})`}
        />
      </Svg>
    </View>
  );
};

/**
 * Branded loading indicator — the Zitch coil turning on its axis, so loading is
 * unmistakably active and on-brand (never blank).
 *
 *   <Loading />                        // full-screen splash (the logo and tagline)
 *   <Loading label="Processing…" />    // full-screen with a status label
 *   <Loading full={false} />           // inline block (coil only)
 */
export const Loading = ({ label, full = true }: { label?: string; full?: boolean }) => {
  const { c } = useTheme();
  const size = full ? 96 : 64;
  // The coil turns on the screen's own background: no halo behind it (review, Nov 2026).

  return (
    <View
      accessible
      accessibilityRole="progressbar"
      accessibilityLabel={label || 'Loading'}
      style={
        full
          ? { flex: 1, alignItems: 'center', justifyContent: 'center', gap: 22 }
          : { alignItems: 'center', justifyContent: 'center', gap: 16, paddingVertical: 28 }
      }
    >
      {full && !label ? <ZLockup height={84} /> : (
      <View style={{ width: size, height: size, alignItems: 'center', justifyContent: 'center' }}>
        {/* A cell slightly taller than the box: its transparent padding overflows,
            leaving the ribbon itself comfortably inside the box. */}
        <ZCoil height={size * 1.1} box={size} />
      </View>
      )}
      {label ? (
        <Text style={{ fontSize: 14, color: c.ink3, fontFamily: font.medium }}>{label}</Text>
      ) : full ? (
        // No status label → the splash treatment: the logo and the tagline.
        <Text style={{ fontSize: 12.5, color: c.ink3, fontFamily: font.medium, letterSpacing: 0.3 }}>Pay. Send. Grow.</Text>
      ) : null}
    </View>
  );
};

/**
 * Compact inline variant — the same coil, sized to sit inside a field or list row
 * (e.g. the bank auto-detect state on Send money). The cell is drawn a little
 * larger than `size` so the ribbon itself (not its transparent padding) fills the
 * box; the layout footprint is still exactly `size` × `size`.
 */
export const LoadingMark = ({ size = 20, label = 'Loading' }: { size?: number; label?: string }) => (
  <View
    accessible
    accessibilityRole="progressbar"
    accessibilityLabel={label}
    style={{ width: size, height: size, alignItems: 'center', justifyContent: 'center' }}
  >
    <ZCoil height={size * 1.3} box={size} />
  </View>
);

export default Loading;

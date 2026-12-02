# App fonts

Manrope, Sora and DM Sans, in the weights `lib/theme.tsx` loads. Each file is the
upstream file from `@expo-google-fonts` with one glyph added: the naira sign
(U+20A6), built from the font's own capital N and the bars of its equals sign.
Nothing else is changed.

Rebuild after a font upgrade: `python3 scripts/build-naira-fonts.py` (needs
`fonttools`).

Licence: SIL Open Font License 1.1, which permits modified copies under the same
licence. Copyright the Manrope Project Authors, the Sora Project Authors and the
DM Sans Project Authors. Licence text: https://openfontlicense.org

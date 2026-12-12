# App fonts

Figtree, in the weights `lib/theme.tsx` loads (400 to 800). Each file is the
upstream file from `@expo-google-fonts/figtree` with one glyph added: the naira
sign (U+20A6), built from the font's own capital N and the bars of its equals
sign. Nothing else is changed.

Figtree replaced Manrope, Sora and DM Sans, so those files were removed.

Rebuild after a font upgrade: `npm ci`, then `python3 scripts/build-naira-fonts.py`
(needs `fonttools`).

Licence: SIL Open Font License 1.1, which permits modified copies under the same
licence. Copyright 2022 The Figtree Project Authors
(https://github.com/erikdkennedy/figtree). Licence text: https://openfontlicense.org

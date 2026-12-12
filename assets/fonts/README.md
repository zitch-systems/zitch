# App fonts

Figtree, in the weights `lib/theme.tsx` loads (400 to 800). Each file is the
upstream file from `@expo-google-fonts/figtree` with three glyphs added, each
measured from the same font so it matches that weight:

- the naira sign (U+20A6): the font's own capital N, crossed by the bars of its
  equals sign;
- the check mark (U+2713): a stroke as thick as the font's l, as tall as its
  capitals;
- "almost equal" (U+2248): two waves on the bars of its equals sign.

Nothing else is changed.

Figtree replaced Manrope, Sora and DM Sans, so those files were removed.

Rebuild after a font upgrade: `npm ci`, then `python3 scripts/build-app-fonts.py`
(needs `fonttools`).

Licence: SIL Open Font License 1.1, which permits modified copies under the same
licence. Copyright 2022 The Figtree Project Authors
(https://github.com/erikdkennedy/figtree). Licence text: https://openfontlicense.org

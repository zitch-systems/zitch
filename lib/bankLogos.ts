// Bank logos bundled with the app, so the bank picker draws them at once instead
// of fetching ~24 images over the network every time it opens (some of the
// originals were 100-200 KB each). 96 px squares, cut from the same files the
// API serves at zitch.ng/assets/banks/. Keyed by our bank slug (Bank.code) and by
// the file name in a logo URL, so a caller holding either one gets the local copy.
// A bank not listed here falls back to its URL, then to a monogram.
/* eslint-disable @typescript-eslint/no-require-imports */
const BY_SLUG: Record<string, number> = {
  access: require('../assets/images/banks/access.png'),
  gtb: require('../assets/images/banks/gtb.png'),
  zenith: require('../assets/images/banks/zenith.png'),
  uba: require('../assets/images/banks/uba.png'),
  firstbank: require('../assets/images/banks/firstbank.png'),
  fcmb: require('../assets/images/banks/fcmb.png'),
  fidelity: require('../assets/images/banks/fidelity.png'),
  wema: require('../assets/images/banks/wema.png'),
  opay: require('../assets/images/banks/opay.png'),
  palmpay: require('../assets/images/banks/palmpay.png'),
  kuda: require('../assets/images/banks/kuda.png'),
  moniepoint: require('../assets/images/banks/moniepoint.png'),
  sterling: require('../assets/images/banks/sterling.png'),
  union: require('../assets/images/banks/union.png'),
  stanbic: require('../assets/images/banks/stanbic.png'),
  ecobank: require('../assets/images/banks/ecobank.png'),
  citi: require('../assets/images/banks/citi.png'),
  globus: require('../assets/images/banks/globus.png'),
  keystone: require('../assets/images/banks/keystone.png'),
  lotus: require('../assets/images/banks/lotus.png'),
  polaris: require('../assets/images/banks/polaris.png'),
  scb: require('../assets/images/banks/scb.png'),
  sparkle: require('../assets/images/banks/sparkle.png'),
  taj: require('../assets/images/banks/taj.png'),
};

// File names used in the logo URLs (zitch.ng/assets/banks/<file>.png).
const BY_FILE: Record<string, string> = {
  'access-bank': 'access',
  'guaranty-trust-bank': 'gtb',
  'zenith-bank': 'zenith',
  'united-bank-for-africa': 'uba',
  'first-bank-of-nigeria': 'firstbank',
  'first-city-monument-bank': 'fcmb',
  'fidelity-bank': 'fidelity',
  'wema-bank': 'wema',
  'paycom': 'opay',
  'palmpay': 'palmpay',
  'kuda-bank': 'kuda',
  'moniepoint-mfb-ng': 'moniepoint',
  'sterling-bank': 'sterling',
  'union-bank-of-nigeria': 'union',
  'stanbic-ibtc-bank': 'stanbic',
  'ecobank-nigeria': 'ecobank',
  'citibank-nigeria': 'citi',
  'globus-bank': 'globus',
  'keystone-bank': 'keystone',
  'lotus-bank': 'lotus',
  'polaris-bank': 'polaris',
  'standard-chartered-bank': 'scb',
  'sparkle-microfinance-bank': 'sparkle',
  'taj-bank': 'taj',
};

/** The bundled logo for a bank, by slug or by its logo URL; undefined if none. */
export function bundledBankLogo(code?: string, logo?: string): number | undefined {
  if (code && BY_SLUG[code]) return BY_SLUG[code];
  const file = (logo || '').split('?')[0].split('/').pop()?.replace(/\.png$/i, '') || '';
  const slug = BY_FILE[file];
  return slug ? BY_SLUG[slug] : undefined;
}

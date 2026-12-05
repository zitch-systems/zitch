import fs from 'fs';
import path from 'path';
import { bundledBankLogo } from '@/lib/bankLogos';

const ROOT = path.join(__dirname, '..', '..');
const SEED = fs.readFileSync(path.join(ROOT, 'backend/utility/management/commands/seed_plans.py'), 'utf8');
const ROWS = [...SEED.matchAll(/\("([a-z0-9_-]+)", "[^"]+", "#[0-9A-Fa-f]{6}", "[0-9]+", LOGO\("([^"]+)"\)/g)]
  .map((m) => ({ slug: m[1], file: m[2] }));

describe('bundled bank logos', () => {
  it('covers every bank the server gives a logo, by slug and by logo URL', () => {
    expect(ROWS.length).toBeGreaterThan(20);
    for (const { slug, file } of ROWS) {
      expect(bundledBankLogo(slug)).toBeDefined();
      expect(bundledBankLogo(undefined, `https://zitch.ng/assets/banks/${file}.png`)).toBe(bundledBankLogo(slug));
      // the website serves the same file the API points at
      expect(fs.existsSync(path.join(ROOT, 'landing/assets/banks', `${file}.png`))).toBe(true);
    }
  });

  it('leaves banks without a bundled logo to their URL or monogram', () => {
    expect(bundledBankLogo('no-such-bank')).toBeUndefined();
    expect(bundledBankLogo(undefined, 'https://example.com/other.png')).toBeUndefined();
    expect(bundledBankLogo()).toBeUndefined();
  });

  it('serves bank logos from our own site, not a third-party raw file host', () => {
    expect(SEED).toContain('LOGO = "https://zitch.ng/assets/banks/{}.png".format');
    expect(SEED).not.toMatch(/LOGO = "https:\/\/raw\.githubusercontent/);
  });
});

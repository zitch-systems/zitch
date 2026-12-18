import { allowedSystemLink, filterSystemPath, systemLinkRoute } from '@/lib/deepLinks';
import { redirectSystemPath } from '@/app/+native-intent';

describe('links from outside the app', () => {
  const TOKEN = 'eyJhbGciOi.payload_part-1.signature';

  it.each([
    ['zitch://waapprove?token=abc', 'waapprove'],
    ['zitch:///waapprove?token=abc', 'waapprove'],
    ['zitchtest://waapprove?token=abc', 'waapprove'],
    [`zitch://wa/approve/${TOKEN}`, `wa/approve/${TOKEN}`],
    [`https://api.zitch.ng/wa/approve/${TOKEN}`, `wa/approve/${TOKEN}`],
    ['zitch://linkbank?code=c1&state=s1', 'linkbank'],
    ['zitch://', ''],
    ['zitch:///', ''],
    ['/', ''],
    ['', ''],
    ['/waapprove?token=abc', 'waapprove'],
  ])('lets %s through', (link, route) => {
    expect(systemLinkRoute(link)).toBe(route);
    expect(allowedSystemLink(link)).toBe(true);
    expect(filterSystemPath(link, true)).toBe(link);
    expect(filterSystemPath(link, false)).toBe(link);
  });

  it.each([
    // A receipt for a payment that never happened, drawn from the link.
    'zitch://txndetail?type=Transfer&amount=500000&status=successful&recipientName=ADA&reference=ZTCH1',
    // A recipient chosen by whoever wrote the link.
    'zitch://sendmoney?identifier=0123456789&mode=bank',
    'zitch://buyairtime?phone=08030000000',
    'zitch://wallet',
    'zitch://home',
    'zitch://resetpassword?ident=a%40b.c&phone=08030000000',
    'zitch://newdevice?challenge=x&id=08030000000',
    'zitch://setthumbprint',
    'zitch:///txndetail?amount=1',
    'zitch://(homepage)/txndetail?amount=1',
    '/txndetail?amount=1',
    'txndetail?amount=1',
  ])('refuses %s', (link) => {
    expect(allowedSystemLink(link)).toBe(false);
    // Started the app: the front door, where sign-in or unlock follows.
    expect(filterSystemPath(link, true)).toBe('/');
    // Arrived while open: ignored, the customer stays where they were.
    expect(filterSystemPath(link, false)).toBe('');
  });

  it.each([
    // Spellings a URL parser reads as a different screen from the one they show.
    'zitch://waapprove@txndetail?amount=1',
    'zitch://waapprove/../txndetail?amount=1',
    'zitch://waapprove%2F..%2Ftxndetail',
    'zitch://%74xndetail?amount=1',
    'zitch://waapprove:80',
    'zitch://waapprove\\txndetail',
    'zitch://wa\tapprove',
    'zitch://waapprove/extra',
    'zitch://wa/approve/a/b',
    'zitch://wa/approve/has%20space',
    'zitch://wa/approve/',
    'zitch://WAAPPROVE?token=abc',
    // The development launcher's host carries any screen in `url` in a release build.
    'zitch://expo-development-client/?url=zitch%3A%2F%2Ftxndetail%3Famount%3D1',
    // Web addresses on any host but ours.
    'https://evil.example/wa/approve/abc',
    'https://api.zitch.ng.evil.example/wa/approve/abc',
    'https://api.zitch.ng@evil.example/wa/approve/abc',
    'https://api.zitch.ng:8443/wa/approve/abc',
    'http://api.zitch.ng/wa/approve/abc',
    'https://api.zitch.ng/txndetail?amount=1',
  ])('refuses the look-alike %s', (link) => {
    expect(allowedSystemLink(link)).toBe(false);
    expect(filterSystemPath(link, false)).toBe('');
  });

  it('reads development addresses only in a development build', () => {
    expect(allowedSystemLink('exp://192.168.1.5:8081', true)).toBe(true);
    expect(allowedSystemLink('exp://192.168.1.5:8081/--/waapprove?token=abc', true)).toBe(true);
    expect(allowedSystemLink('exp://192.168.1.5:8081/--/txndetail?amount=1', true)).toBe(false);
    expect(allowedSystemLink('zitch://expo-development-client/?url=x', true)).toBe(true);
    expect(allowedSystemLink('exp://192.168.1.5:8081/--/waapprove?token=abc', false)).toBe(false);
  });

  it('never throws, whatever it is handed', () => {
    for (const value of [undefined, null, 42, {}, [], Symbol.iterator, 'zitch://%', '\u0000', 'a'.repeat(100000)]) {
      expect(() => filterSystemPath(value, true)).not.toThrow();
      expect(() => filterSystemPath(value, false)).not.toThrow();
    }
    expect(filterSystemPath(undefined, true)).toBe('/');
    expect(filterSystemPath({ toString() { throw new Error('no'); } }, false)).toBe('');
  });

  it('is what the router calls', () => {
    expect(redirectSystemPath({ path: 'zitch://waapprove?token=abc', initial: true }))
      .toBe('zitch://waapprove?token=abc');
    expect(redirectSystemPath({ path: 'zitch://txndetail?amount=1', initial: true })).toBe('/');
    expect(redirectSystemPath({ path: 'zitch://txndetail?amount=1', initial: false })).toBe('');
  });
});

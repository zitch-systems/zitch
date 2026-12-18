/**
 * The caller's own address, for the per-IP rate limit and the audit log.
 *
 * On Render the connection always comes from one of the platform's internal
 * proxies (10.x), and the right-most X-Forwarded-For entry is another of them.
 * Counting a fixed number of hops from the right therefore picked an internal
 * address that every caller shares, so the per-IP limit was a handful of global
 * buckets. Behind Cloudflare the same count picks Cloudflare's edge, which
 * every customer of that edge shares.
 *
 * This is the rule the backend uses (backend/common/ratelimit.py,
 * rightmost_public_ip): a caller can only PREPEND to X-Forwarded-For and every
 * proxy APPENDS, so the right-most PUBLIC entry is the address that connected
 * to the platform's edge, whatever the client wrote in the header. When that
 * address is a Cloudflare edge, the caller is the one Cloudflare names in
 * CF-Connecting-IP.
 *
 * One addition: the forwarding headers are read only when the connection
 * itself comes from a private address, that is from a proxy inside the
 * platform's network. A caller that reaches the process directly is counted by
 * its own address and cannot choose a bucket by sending the headers.
 */
import { BlockList, isIP } from 'node:net';
import type { IncomingHttpHeaders } from 'node:http';
import type { Express, Request } from 'express';

type Family = 'ipv4' | 'ipv6';

interface Address {
  address: string;
  family: Family;
}

function blockList(ranges: readonly string[]): BlockList {
  const list = new BlockList();
  for (const range of ranges) {
    const [network, prefix] = range.split('/') as [string, string];
    list.addSubnet(network, Number(prefix), isIP(network) === 6 ? 'ipv6' : 'ipv4');
  }
  return list;
}

/** Cloudflare's published proxy ranges, the same list as the backend's
 * CLOUDFLARE_PROXY_NETWORKS. CF-Connecting-IP is believed only from these. */
const CLOUDFLARE = blockList([
  '173.245.48.0/20', '103.21.244.0/22', '103.22.200.0/22', '103.31.4.0/22',
  '141.101.64.0/18', '108.162.192.0/18', '190.93.240.0/20', '188.114.96.0/20',
  '197.234.240.0/22', '198.41.128.0/17', '162.158.0.0/15', '104.16.0.0/13',
  '104.24.0.0/14', '172.64.0.0/13', '131.0.72.0/22',
  '2400:cb00::/32', '2606:4700::/32', '2803:f800::/32', '2405:b500::/32',
  '2405:8100::/32', '2a06:98c0::/29', '2c0f:f248::/32',
]);

/** Addresses that can never be a caller on the internet: private networks, the
 * platform's own proxies, loopback, link-local, documentation, benchmarking,
 * multicast and reserved space. Kept to ranges that are never routed, because
 * an address wrongly listed here would be skipped and the entry to its left,
 * which the client wrote, would be used instead. */
const NOT_PUBLIC = blockList([
  '0.0.0.0/8', '10.0.0.0/8', '100.64.0.0/10', '127.0.0.0/8', '169.254.0.0/16',
  '172.16.0.0/12', '192.0.0.0/24', '192.0.2.0/24', '192.168.0.0/16',
  '198.18.0.0/15', '198.51.100.0/24', '203.0.113.0/24', '224.0.0.0/4', '240.0.0.0/4',
  '::/128', '::1/128', '64:ff9b:1::/48', '100::/64', '2001:db8::/32',
  'fc00::/7', 'fe80::/10', 'ff00::/8',
]);

function parse(raw: string | undefined): Address | null {
  let value = (raw ?? '').trim();
  // An IPv4 peer on a dual-stack socket is reported as ::ffff:a.b.c.d.
  if (value.toLowerCase().startsWith('::ffff:') && isIP(value.slice(7)) === 4) {
    value = value.slice(7);
  }
  const version = isIP(value);
  if (version === 0) return null;
  return { address: value, family: version === 4 ? 'ipv4' : 'ipv6' };
}

function isPublic(ip: Address): boolean {
  return !NOT_PUBLIC.check(ip.address, ip.family);
}

function headerText(value: string | string[] | undefined): string {
  return Array.isArray(value) ? value.join(',') : (value ?? '');
}

export function clientIp(
  headers: IncomingHttpHeaders,
  socketAddress: string | undefined,
): string {
  const peer = parse(socketAddress);
  if (peer && isPublic(peer)) return peer.address;

  const publicChain = headerText(headers['x-forwarded-for'])
    .split(',')
    .map(parse)
    .filter((ip): ip is Address => ip !== null && isPublic(ip));
  const adjacent = publicChain[publicChain.length - 1];
  if (adjacent) {
    if (CLOUDFLARE.check(adjacent.address, adjacent.family)) {
      const named = parse(headerText(headers['cf-connecting-ip']));
      if (named && isPublic(named)) return named.address;
    }
    return adjacent.address;
  }
  return peer?.address ?? 'unknown';
}

/** Makes req.ip the caller's address (above) for every request this app
 * handles, so the rate limit, the audit log and any later code agree on it.
 * Express's "trust proxy" hop count is not used for the address. */
export function installClientIp(app: Express): void {
  Object.defineProperty(app.request, 'ip', {
    configurable: true,
    enumerable: true,
    get(this: Request): string {
      return clientIp(this.headers, this.socket?.remoteAddress);
    },
  });
}

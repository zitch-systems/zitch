/**
 * Which links from outside the app may open a screen.
 *
 * Expo Router gives every file under app/ a URL, so `zitch://<any screen>?<any
 * parameters>` opened that screen, with those parameters, from a web page, a QR
 * code, a text message or another app. Several screens draw what their
 * parameters say. The receipt screen showed the amount, recipient, status and
 * reference straight from the link: a "successful transfer" receipt for a
 * payment that never happened, inside the real app. Send money and Buy airtime
 * opened with a recipient chosen by whoever wrote the link.
 *
 * Three places are linked to from outside, and nothing else is: the WhatsApp
 * approval (its custom-scheme form and its https form) and the return from
 * linking a bank. Every other link is refused before the router sees it. Moving
 * between screens inside the app does not pass through here.
 *
 * The comparison is deliberately exact. A link is allowed only when everything
 * before its query is one of the forms below, character for character, so a
 * spelling the router would read differently (an encoded letter, `..`, a user
 * name before an `@`, a port) is not on the list and is refused.
 */

/** Hosts whose https links the app is registered to open. */
const APP_LINK_HOSTS = new Set(['api.zitch.ng']);

/** The characters an approval token is made of (lib/pendingApproval checks the rest). */
const APPROVAL_TOKEN = /^[A-Za-z0-9._-]{1,512}$/;

/**
 * The screen a link from outside names, without its query: `waapprove`,
 * `wa/approve/abc`, or `` for the app's front door. `null` when the link is a web
 * address on a host that is not ours. `dev` reads Expo Go addresses
 * (`exp://host/--/screen`) the way the router does in development.
 */
export function systemLinkRoute(raw: unknown, dev = false): string | null {
  const value = String(raw ?? '').trim();
  const end = value.search(/[?#]/);
  let head = end === -1 ? value : value.slice(0, end);
  const scheme = /^([A-Za-z][A-Za-z0-9+.-]*):/.exec(head);
  if (scheme) {
    const name = scheme[1].toLowerCase();
    let rest = head.slice(scheme[0].length);
    if (name === 'http' || name === 'https') {
      // The router drops the origin of a web address and routes on its path.
      const web = /^\/\/([^/]*)(.*)$/.exec(rest);
      if (name !== 'https' || !web || !APP_LINK_HOSTS.has(web[1].toLowerCase())) return null;
      rest = web[2];
    } else if (dev && (name === 'exp' || name === 'exps')) {
      const marker = rest.indexOf('/--/');
      rest = marker === -1 ? '' : rest.slice(marker + 4);
    } else {
      // A custom scheme has no host: everything after `scheme://` is the path.
      rest = rest.replace(/^\/\//, '');
    }
    head = rest;
  }
  return head.replace(/^\/+|\/+$/g, '');
}

/** True when a link from outside the app may open the screen it names. */
export function allowedSystemLink(raw: unknown, dev = false): boolean {
  const route = systemLinkRoute(raw, dev);
  if (route === null) return false;
  if (route === '' || route === 'waapprove' || route === 'linkbank') return true;
  // The development launcher hands the project address over on this host. In a
  // release build the same host would carry any screen in its `url` parameter.
  if (dev && route === 'expo-development-client') return true;
  const approval = /^wa\/approve\/([^/]+)$/.exec(route);
  return approval !== null && APPROVAL_TOKEN.test(approval[1]);
}

/**
 * What the router should open for a link from outside: the link itself when it
 * is allowed. Otherwise the front door when the link started the app (the usual
 * sign-in or unlock follows), and nothing when the app was already open, so the
 * customer stays on the screen they were on. Never throws: a failure here would
 * stop the app from starting.
 */
export function filterSystemPath(path: unknown, initial: boolean, dev = false): string {
  try {
    if (typeof path === 'string' && allowedSystemLink(path, dev)) return path;
  } catch {
    // Refused below.
  }
  return initial ? '/' : '';
}

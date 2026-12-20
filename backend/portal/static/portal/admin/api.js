// Zitch Admin — live API layer over /api/ops/ (token in localStorage; every
// call is POST JSON with a Bearer header, mirroring the app's auth scheme).
window.ZAPI = (function () {
  const D = window.ZADM;
  // Storage can throw (private mode, blocked site data) and a hand-edited or
  // truncated zops_me used to crash the whole console before it rendered.
  const store = {
    get(key) { try { return localStorage.getItem(key); } catch (e) { return null; } },
    set(key, value) { try { localStorage.setItem(key, value); } catch (e) { /* session-only */ } },
    del(key) { try { localStorage.removeItem(key); } catch (e) { /* nothing stored */ } },
  };
  let token = store.get('zops_token') || '';
  let me = null;
  try { me = JSON.parse(store.get('zops_me') || 'null'); } catch (e) { me = null; }
  if (token && !me) { token = ''; store.del('zops_token'); }

  async function send(url, body) {
    let res;
    try {
      res = await fetch(url, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...(token ? { Authorization: 'Bearer ' + token } : {}) },
        body: JSON.stringify(body || {}),
      });
    } catch (e) {
      const error = new Error('Network error — check your connection and try again');
      error.code = 'network';
      throw error;
    }
    const data = await res.json().catch(() => ({}));
    return { res, data };
  }

  async function call(path, body) {
    const { res, data } = await send('/api/ops/' + path + '/', body);
    if (res.status === 401 && path !== 'login') {
      logout('expired');
      const error = new Error(data.message || 'Session expired — sign in again');
      error.code = 'unauthorized';
      throw error;
    }
    if (!res.ok) {
      const error = new Error(data.message || ('Request failed (' + res.status + ')'));
      error.code = data.code;
      error.status = res.status;
      throw error;
    }
    return data;
  }

  async function login(identifier, password, code = '') {
    const data = await call('login', { identifier, password, code });
    token = data.token;
    me = { role: data.role, caps: data.caps, name: data.name, email: data.email };
    store.set('zops_token', token);
    store.set('zops_me', JSON.stringify(me));
    return me;
  }
  // reason: 'manual' (sign-out button) or 'expired' (a 401 from any call). The
  // shell listens for the event so an expired session returns to the sign-in
  // screen instead of leaving a signed-in UI whose every action fails.
  function logout(reason) {
    const hadSession = !!token;
    // Revoke the token server-side (best-effort, fire-and-forget) — clearing
    // localStorage alone left the admin-scoped token valid until its TTL.
    if (token) {
      fetch('/api/ops/logout/', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', Authorization: 'Bearer ' + token },
        body: '{}',
      }).catch(() => {});
    }
    token = ''; me = null;
    store.del('zops_token');
    store.del('zops_me');
    if (hadSession) {
      window.dispatchEvent(new CustomEvent('zops:logout', { detail: { reason: reason || 'manual' } }));
    }
  }

  // ---- section loaders: fetch -> mutate ZADM in place -------------------- //
  const load = {
    summary: async () => {
      const s = await call('summary');
      D.SUMMARY = s; D.VOLUME_14D = s.volume_14d; D.PROVIDERS = s.providers;
    },
    users: async (q) => { const r = await call('users', { q }); D.USERS = r.rows; D.USERS_TOTAL = r.total; },
    txns: async (q, type, includeReviews = true) => {
      const txns = await call('transactions', { q, type });
      D.TXNS = txns.rows;
      if (!includeReviews) return;
      if (!(me && me.caps && me.caps.money)) {
        D.APPROVALS = [];
        D.REVERSAL_CASES = [];
        D.CARD_FUNDING_CASES = [];
        D.FUNDING_REVIEW_CASES = [];
        D.UNBACKED_CASES = [];
        return;
      }
      const [approvals, reversals, cards, funding, unbacked] = await Promise.all([
        call('approvals', { status: 'pending' }),
        call('txn/reversal-cases'),
        call('txn/card-funding-cases'),
        call('txn/funding-review-cases'),
        call('txn/unbacked-balances'),
      ]);
      D.APPROVALS = approvals.rows;
      D.REVERSAL_CASES = reversals.cases || [];
      D.REVERSAL_DISPOSITIONS = reversals.dispositions || [];
      D.CARD_FUNDING_CASES = cards.cases || [];
      D.CARD_FUNDING_DISPOSITIONS = cards.dispositions || [];
      D.FUNDING_REVIEW_CASES = funding.cases || [];
      D.FUNDING_REVIEW_DISPOSITIONS = funding.dispositions || [];
      D.UNBACKED_CASES = unbacked.cases || [];
    },
    inbox: async () => { D.CONVOS = (await call('inbox')).rows; },
    broadcasts: async () => {
      const [r, a] = await Promise.all([call('broadcasts'), call('approvals', { status: 'pending' })]);
      D.BROADCASTS = r.rows; D.BC_META = { opted_in: r.opted_in, linked: r.linked };
      D.APPROVALS = a.rows;
    },
    audit: async (q) => { D.AUDIT = (await call('audit', { q })).rows; },
    fx: async () => { D.FX = await call('fx'); },
    products: async () => {
      const r = await call('products');
      D.LOANS = r.loans; D.SAVINGS = r.savings; D.CARDS = r.cards; D.MATURED_DUE = r.matured_due;
    },
    kyc: async () => { D.KYCQ = (await call('kyc-queue')).rows; },
    recon: async () => { const r = await call('recon'); D.RECON = r; D.PROVIDERS = r.providers; },
    ai: async () => { D.AI = await call('ai'); },
    aiConfig: async () => {
      // Settings-capability only, and it may legitimately 403 for a support
      // operator viewing the AI page — that must not blank the whole view.
      // Only a 403 means "not your role"; anything else is a failed load and is
      // shown as one rather than as a permissions message.
      try { D.AI_CFG = await call('ai-config'); }
      catch (e) { D.AI_CFG = e.status === 403 ? { denied: true, message: e.message } : { failed: true, message: e.message }; }
    },
    djangoAdmin: async () => {
      try { D.DJANGO_ADMIN = await call('django-admin'); }
      catch (e) { D.DJANGO_ADMIN = { available: false, message: e.message }; }
    },
    settings: async () => {
      const r = await call('settings');
      D.SETTINGS = r.settings; D.TEAM = r.team; D.PERMS = r.perms; D.ROLES = r.roles;
    },
  };

  // which loaders feed which nav view (portal.jsx refreshes on view switch)
  const VIEW_LOADERS = {
    overview: ['summary'], users: ['users'], kyc: ['kyc'], txns: ['txns'],
    fx: ['fx'], products: ['products'], wa: ['inbox'], broadcasts: ['broadcasts'],
    ai: ['ai', 'aiConfig'], recon: ['recon'], audit: ['audit'], settings: ['settings', 'djangoAdmin'],
  };
  async function loadView(view, ...args) {
    await Promise.all((VIEW_LOADERS[view] || []).map((k) => load[k](...args)));
  }

  // ---- actions (every one audit-logged server-side) ---------------------- //
  const actions = {
    userAction: (user_id, action) => call('user-action', { user_id, action }),
    kycReview: (user_id, approve) => call('kyc-review', { user_id, approve }),
    txnRequery: (reference) => call('txn-requery', { reference }),
    reversalResolution: (payload) => call('txn/reversal-resolution', payload),
    cardFundingResolution: (payload) => call('txn/card-funding-resolution', payload),
    fundingResolution: (payload) => call('txn/funding-resolution', payload),
    unbackedWriteoff: (payload) => call('txn/unbacked-writeoff', payload),
    reconEvidence: (customer, days) => call('recon/evidence', { customer, days }),
    fxMargin: (bps) => call('fx-margin', { bps }),
    fxCorridor: (currency, enabled) => call('fx-corridor', { currency, enabled }),
    cardAction: (card_id, status) => call('card-action', { card_id, status }),
    loanRemind: (reference) => call('loan-remind', { reference }),
    runMaturities: () => call('run-maturities'),
    runRecon: () => call('run-recon'),
    thread: (msisdn) => call('thread', { msisdn }),
    convAi: (msisdn, enabled) => call('conv-ai', { msisdn, enabled }),
    aiGlobal: (enabled) => call('ai-global', { enabled }),
    settingSave: (key, value) => call('setting-save', { key, value }),
    aiConfigSave: (cfg) => call('ai-config-save', cfg),
    aiTest: () => call('ai-test'),
    aiVoiceSave: (cfg) => call('ai-voice-save', cfg),
    // the three conversation actions live on the WhatsApp app's ops routes
    handover: (msisdn) => opsCall('handover', { msisdn }),
    returnBot: (msisdn) => opsCall('return-to-bot', { msisdn }),
    reply: (msisdn, text) => opsCall('reply', { msisdn, text }),
    broadcast: (template_name, category) => opsCall('broadcast', { template_name, category }),
    approvalDecide: (id, approve, note) => call('approvals-decide', { id, approve, note: note || '' }),
  };
  async function opsCall(path, body) {
    const { res, data } = await send('/api/whatsapp/ops/' + path + '/', body);
    // Same expiry handling as call(): drop the dead session instead of leaving
    // the UI signed-in with every WhatsApp action failing opaquely.
    if (res.status === 401) { logout('expired'); throw new Error(data.message || 'Session expired — sign in again'); }
    if (!res.ok) throw new Error(data.message || 'Request failed');
    return data;
  }

  return { call, login, logout, load, loadView, ...actions, get me() { return me; }, get token() { return token; } };
})();

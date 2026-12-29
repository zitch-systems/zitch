// Zitch Admin — app shell: login, sidebar, topbar, routing, live data refresh
const { useState, useEffect } = React;

function Login({ onDone, notice }) {
  const [ident, setIdent] = useState('');
  const [pw, setPw] = useState('');
  const [code, setCode] = useState('');
  // Which second factor the server asked for: '' (none yet), 'email' (a code
  // it emailed) or 'totp' (an authenticator app).
  const [factor, setFactor] = useState('');
  const [info, setInfo] = useState('');
  const [err, setErr] = useState('');
  const [busy, setBusy] = useState(false);
  const attempt = async (withCode) => {
    setBusy(true); setErr('');
    try { await ZAPI.login(ident, pw, withCode); onDone(); }
    catch (ex) {
      if (ex.code === 'email_code_required') {
        setFactor('email'); setCode(''); setInfo(ex.message);
      } else if (ex.code === 'email_code_invalid') {
        setFactor('email'); setCode(''); setErr(ex.message);
      } else if (ex.code === 'email_code_expired') {
        setFactor('email'); setCode(''); setInfo(''); setErr(ex.message);
      } else if (ex.code === 'mfa_required' || ex.code === 'mfa_invalid') {
        setFactor('totp'); setCode(''); setInfo('');
        if (ex.code === 'mfa_invalid') setErr(ex.message); else setInfo(ex.message);
      } else {
        setErr(ex.message);
      }
    }
    setBusy(false);
  };
  const submit = (e) => { e.preventDefault(); attempt(code); };
  const resetFactor = () => { setCode(''); setFactor(''); setInfo(''); };
  const needsCode = !!factor;
  return (
    <div className="login-veil">
      <form className="card login-card" onSubmit={submit}>
        <img src="/static/portal/assets/brand/zitch-coil-128.png" alt="Zitch" style={{ width: 42, margin: '0 auto 10px' }} />
        <div className="card-title" style={{ textAlign: 'center' }}>ZITCH <em>Admin</em></div>
        <p className="dim sm" style={{ textAlign: 'center', margin: '4px 0 16px' }}>Staff sign-in · every action is audit-logged</p>
        <label className="f-label" htmlFor="ops-login-identifier">Email / username</label>
        <input id="ops-login-identifier" className="f-input" autoComplete="username" value={ident}
          onChange={(e) => { setIdent(e.target.value); resetFactor(); }} autoFocus />
        <label className="f-label" htmlFor="ops-login-password">Password</label>
        <input id="ops-login-password" className="f-input" type="password" autoComplete="current-password"
          value={pw} onChange={(e) => { setPw(e.target.value); resetFactor(); }} />
        {needsCode && <>
          <label className="f-label" htmlFor="ops-login-code">{factor === 'email' ? 'Code from your email' : 'Authenticator code'}</label>
          <input autoFocus id="ops-login-code" className="f-input" inputMode="numeric" autoComplete="one-time-code"
            maxLength={6} value={code} onChange={(e) => setCode(e.target.value.replace(/\D/g, ''))} />
        </>}
        {info && !err && <div role="status" className="note" style={{ marginTop: 10 }}><Icon name="lock" size={14} /> {info}</div>}
        {!info && !err && notice && <div role="status" className="note" style={{ marginTop: 10 }}><Icon name="lock" size={14} /> {notice}</div>}
        {err && <div role="alert" className="note warn" style={{ marginTop: 10 }}><Icon name="alert" size={14} /> {err}</div>}
        <button className="btn primary w100" style={{ marginTop: 14 }} disabled={busy || !ident || !pw || (needsCode && code.length !== 6)}>
          {busy ? 'Signing in…' : needsCode ? 'Verify and sign in' : 'Sign in'}
        </button>
        {factor === 'email' && (
          <button type="button" className="btn ghost w100" style={{ marginTop: 8 }} disabled={busy} onClick={() => attempt('')}>
            Email me a new code
          </button>
        )}
      </form>
    </div>
  );
}

function BillProviders({ revision, toast, refresh }) {
  const { can } = useRole();
  const [rows, setRows] = useState([]);
  const [busy, setBusy] = useState('');
  const [error, setError] = useState('');
  useEffect(() => {
    if (!can.settings || busy) return;
    let ignore = false;
    ZAPI.call('bill-providers', {}).then((data) => {
      if (!ignore) { setRows(data.services); setError(''); }
    }).catch((e) => { if (!ignore) { setError(e.message); setRows([]); } });
    return () => { ignore = true; };
  }, [revision, can.settings, busy]);
  if (!can.settings) return <Card title="Settings access required" />;
  const change = async (row, provider, label) => {
    if (busy || row.provider === provider) return;
    setBusy(row.service);
    try {
      if (!(await confirmAction({
        title: label === 'Off' ? 'Turn off exam PINs?' : 'Switch ' + row.label + ' to ' + label + '?',
        body: 'This applies immediately to all new orders in the app and on WhatsApp. Pending orders keep their original provider.',
        confirmLabel: label === 'Off' ? 'Turn off' : 'Switch to ' + label,
      }))) return;
      const data = await ZAPI.call('bill-providers', { service: row.service, provider, expected: row.provider });
      setRows(data.services);
      toast(row.label + ' updated');
    } catch (e) { toast('Error · ' + e.message); }
    finally { setBusy(''); }
  };
  return <>
    <PageHead title="Bill providers" sub="Choose who fulfils each service in the app and on WhatsApp. Changes apply to all customers." />
    <Card title="Live payment routing" sub="Wema handles bank transfers and collections. Pending payments keep their original provider.">
      {error && <div role="alert">{error} <button className="btn ghost" onClick={refresh}>Retry</button></div>}
      {!error && !rows.length && <p role="status">Loading providers…</p>}
      {rows.map((row) => (
        <div key={row.service} style={{display:'flex', alignItems:'center', justifyContent:'space-between', flexWrap:'wrap', gap:12, padding:'18px 0', borderBottom:'1px solid var(--line)'}}>
          <div style={{flex:'1 1 240px'}}>
            <strong>{row.label}</strong>
            {row.service === 'exam' && <div className="dim">WAEC and JAMB are available through VTpass only.</div>}
            {row.blocker && <div className="dim">{row.blocker}</div>}
          </div>
          <div role="group" aria-label={row.label} style={{display:'flex', gap:8}}>
            {['wema', 'vtpass'].map((provider) => {
              const label = provider === 'vtpass' ? 'VTpass' : row.service === 'exam' ? 'Off' : 'Wema';
              const active = row.provider === provider;
              return <button key={provider} aria-pressed={active} className={'btn ' + (active ? 'primary' : 'ghost')}
                style={{minWidth:98}} disabled={!!busy || (!active && provider === 'vtpass' && !!row.blocker)}
                onClick={() => change(row, provider, label)}>{active ? '✓ ' : ''}{label}</button>;
            })}
          </div>
        </div>
      ))}
      <p className="dim">Betting and Remita use their existing Wema routes where available. Provider changes are recorded in the audit log.</p>
    </Card>
  </>;
}

const NAV = [
  { key: 'overview', label: 'Overview', icon: 'home' },
  { key: 'users', label: 'Users & KYC', icon: 'users' },
  { key: 'kyc', label: 'KYC queue', icon: 'shield' },
  { key: 'txns', label: 'Transactions', icon: 'txns' },
  { key: 'fx', label: 'FX & Treasury', icon: 'fx' },
  { key: 'bill-providers', label: 'Bill providers', icon: 'gear' },
  { key: 'products', label: 'Products', icon: 'card' },
  { key: 'wa', label: 'WhatsApp', icon: 'chat' },
  { key: 'signups', label: 'Sign-ups', icon: 'user' },
  { key: 'broadcasts', label: 'Broadcasts', icon: 'megaphone' },
  { key: 'ai', label: 'AI controls', icon: 'spark' },
  { key: 'aiperf', label: 'AI performance', icon: 'chart' },
  { key: 'recon', label: 'Providers & recon', icon: 'refresh' },
  { key: 'audit', label: 'Audit log', icon: 'file' },
  { key: 'settings', label: 'Settings & team', icon: 'gear' },
];
const VIEW_KEYS = NAV.map((n) => n.key);

// The open view lives in the URL hash (#/users), so a reload, a bookmark or a
// link pasted to a colleague lands on the same page instead of Overview.
function viewFromHash() {
  const key = (window.location.hash || '').replace(/^#\/?/, '').split(/[/?]/)[0];
  return VIEW_KEYS.includes(key) ? key : 'overview';
}

// One view throwing while it renders must not take the whole console down to
// a white screen: show a retry card for that view and keep the shell working.
class ViewBoundary extends React.Component {
  constructor(props) { super(props); this.state = { error: null }; }
  static getDerivedStateFromError(error) { return { error }; }
  componentDidCatch(error) { if (window.console) console.error('Console view failed', error); }
  render() {
    if (!this.state.error) return this.props.children;
    return (
      <Card title="This page hit an error">
        <p className="dim" style={{ marginTop: 0 }}>{String(this.state.error.message || this.state.error)}</p>
        <button className="btn primary" onClick={() => { this.setState({ error: null }); this.props.onRetry(); }}>Try again</button>
      </Card>
    );
  }
}

function AdminApp() {
  const [authed, setAuthed] = useState(!!ZAPI.token);
  const [notice, setNotice] = useState('');
  const [view, setViewState] = useState(viewFromHash);
  const [ver, setVer] = useState(0);          // bump -> views re-read window.ZADM
  const [loading, setLoading] = useState(false);
  // Which view's data has finished loading. A view renders only once its data
  // is in, so a slow request shows "Loading…" rather than "No users match."
  const [ready, setReady] = useState({ view: null, error: '' });
  const [updated, setUpdated] = useState(null);
  const [navOpen, setNavOpen] = useState(false);
  // A search to start another page with (Sign-ups: Open chat, Open customer).
  // Held here so a customer's number never goes into the address bar.
  const [jump, setJump] = useState(null);
  // True while the drawer is open because the mouse reached the window's left
  // edge (narrow windows): leaving the drawer then closes it again. Opened with
  // the menu button, it stays open until closed.
  const hoverNav = React.useRef(false);
  const openNavOnHover = () => { if (!navOpen) { hoverNav.current = true; setNavOpen(true); } };
  const closeHoverNav = () => { if (hoverNav.current) { hoverNav.current = false; setNavOpen(false); } };
  const [toasts, setToasts] = useState([]);
  const seq = React.useRef(0);

  const dismiss = (id) => setToasts((t) => t.filter((x) => x.id !== id));
  const toast = (raw) => {
    const id = Date.now() + Math.random();
    const { kind, text } = toastKind(raw);
    setToasts((t) => [...t.slice(-3), { id, kind, text }]);
    setTimeout(() => dismiss(id), kind === 'error' ? 7000 : 3600);
  };

  const setView = (key) => {
    hoverNav.current = false;
    setNavOpen(false);
    if (key === view) return;
    window.location.hash = '#/' + key;   // hashchange updates the state
  };
  const openWith = (key, q) => { setJump({ view: key, fields: { q } }); setView(key); };
  useEffect(() => {
    const onHash = () => {
      const next = viewFromHash();
      setJump((j) => (j && j.view === next ? j : null));
      setViewState(next);
    };
    window.addEventListener('hashchange', onHash);
    return () => window.removeEventListener('hashchange', onHash);
  }, []);

  useEffect(() => {
    const onLogout = (e) => {
      seq.current += 1;
      setAuthed(false);
      setReady({ view: null, error: '' });
      setNotice(e.detail && e.detail.reason === 'expired' ? 'Your session expired. Sign in again to continue.' : '');
    };
    window.addEventListener('zops:logout', onLogout);
    return () => window.removeEventListener('zops:logout', onLogout);
  }, []);

  const refresh = async (v) => {
    const target = v || view;
    const mine = ++seq.current;
    setLoading(true);
    try {
      await ZAPI.loadView(target);
      if (mine !== seq.current) return;
      setVer((x) => x + 1);
      setReady({ view: target, error: '' });
      setUpdated(new Date());
    } catch (ex) {
      if (mine !== seq.current) return;
      if (!ZAPI.token) return;            // the logout event handles it
      setReady((r) => (r.view === target ? r : { view: target, error: ex.message }));
      toast('⚠ ' + ex.message);
    } finally {
      if (mine === seq.current) setLoading(false);
    }
  };

  useEffect(() => { if (authed) refresh(view); }, [authed, view]);

  useEffect(() => {
    const label = (NAV.find((n) => n.key === view) || {}).label || 'Admin';
    document.title = (authed ? label + ' · ' : '') + 'Zitch Admin';
  }, [view, authed]);

  if (!authed) return <Login notice={notice} onDone={() => { setNotice(''); setAuthed(true); }} />;
  const me = ZAPI.me || { role: 'read_only', caps: {}, name: '' };

  const VIEWS = {
    overview: Overview, users: Users, kyc: KycQueue, txns: Transactions, fx: Fx, products: Products, 'bill-providers': BillProviders,
    wa: WaInbox, signups: SignUps, broadcasts: Broadcasts, ai: AiControls, aiperf: AiPerformance, recon: Recon, audit: Audit, settings: Settings,
  };
  const View = VIEWS[view];
  // Keep list filters, selected customer and page on refresh.
  const viewKey = ['users', 'txns', 'kyc', 'wa', 'signups', 'aiperf', 'broadcasts', 'audit', 'products', 'bill-providers', 'recon'].includes(view) ? view : view + ':' + ver;
  const ctx = { role: me.role, can: me.caps || {} };
  const isReady = ready.view === view;

  return (
    <RoleCtx.Provider value={ctx}>
      <div className={'shell' + (navOpen ? ' nav-open' : '')} data-screen-label={'Admin · ' + view}>
        <div className="side-edge" aria-hidden="true" onMouseEnter={openNavOnHover}></div>
        <aside className="side" aria-label="Sections" onMouseLeave={closeHoverNav}>
          <div className="side-brand">
            <img src="/static/portal/assets/brand/zitch-coil-128.png" alt="Zitch" />
            <span>ZITCH <em>Admin</em></span>
          </div>
          <nav className="side-nav">
            {NAV.filter((n) => n.key !== 'bill-providers' || ctx.can.settings).map((n) => (
              <a key={n.key} href={'#/' + n.key} title={n.label} className={'side-link' + (view === n.key ? ' on' : '')}
                aria-current={view === n.key ? 'page' : undefined}
                onClick={(e) => { e.preventDefault(); setView(n.key); }}>
                <Icon name={n.icon} size={17} /> <span className="side-label">{n.label}</span>
              </a>
            ))}
          </nav>
          <div className="side-foot">
            <a className="side-link" href="/"><Icon name="logout" size={16} /> <span className="side-label">Back to site</span></a>
          </div>
        </aside>
        <div className="side-scrim" onClick={() => setNavOpen(false)}></div>
        <div className="main">
          <header className="topbar">
            <button className="icon-btn nav-toggle" aria-label="Open menu" onClick={() => { hoverNav.current = false; setNavOpen((o) => !o); }}>
              <Icon name="menu" size={18} />
            </button>
            <div className={'env-pill' + (loading ? ' busy' : '')}><span className="dot"></span> {loading ? 'Loading…' : 'Live'}</div>
            {updated && !loading && <span className="sm dim updated" title={updated.toLocaleString()}>
              Updated {updated.toLocaleTimeString('en-NG', { hour: '2-digit', minute: '2-digit' })}
            </span>}
            <div style={{ flex: 1 }}></div>
            <button className="icon-btn" title="Refresh this page's data" aria-label="Refresh"
              disabled={loading} onClick={() => refresh(view)}>
              <Icon name="refresh" size={16} style={loading ? { animation: 'zspin 1s linear infinite' } : undefined} />
            </button>
            <span className="role-pick" title="Your role — set by a super admin in Django admin">
              <Icon name="shield" size={15} />
              <span className="sm dim">Role</span>
              <b style={{ fontSize: 13 }}>{(me.role || '').replace(/_/g, ' ')}</b>
            </span>
            <div className="me">
              <span className="avatar">{initials(me.name)}</span> <span className="me-name">{me.name}</span>
            </div>
            <button className="icon-btn" title="Sign out" aria-label="Sign out" onClick={() => ZAPI.logout('manual')}>
              <Icon name="logout" size={16} />
            </button>
          </header>
          <main className="content">
            {isReady && !ready.error && (
              <ViewBoundary key={viewKey} onRetry={() => refresh(view)}>
                <View revision={ver} toast={toast} refresh={() => refresh(view)} openWith={openWith}
                  initial={jump && jump.view === view ? jump.fields : undefined} />
              </ViewBoundary>
            )}
            {isReady && ready.error && (
              <Card title="This page couldn't load">
                <p className="dim" style={{ marginTop: 0 }}>{ready.error}</p>
                <button className="btn primary" onClick={() => refresh(view)}>Try again</button>
              </Card>
            )}
            {!isReady && <ViewLoader text={'Loading ' + ((NAV.find((n) => n.key === view) || {}).label || '').toLowerCase() + '…'} />}
          </main>
        </div>
        <ToastHost toasts={toasts} onDismiss={dismiss} />
        <ConfirmHost />
      </div>
    </RoleCtx.Provider>
  );
}

ReactDOM.createRoot(document.getElementById('root')).render(<AdminApp />);

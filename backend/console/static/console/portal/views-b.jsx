// Zitch Admin (demo bundle) — views B: WhatsApp inbox, Broadcasts, AI controls,
// Audit log, Settings. Conversation and broadcast actions resolve locally
// through doAct and patch local state only — no message is sent, no broadcast
// goes out. The live bundle under static/portal/admin/ is the one that does.
const { useState } = React;
const DB = window.ZADM;

// ================= WHATSAPP INBOX =================
const REASON_TONE = { staff: 'pending', error: 'failed', unclear: 'failed', no_reply: 'failed', signup: 'none' };
const ATTENTION = { unresolved: 'Unresolved', staff: 'Waiting for staff', unclear: "Didn't understand", error: 'Error', no_reply: 'No reply', signup: 'Sign-up not finished' };

function WaInbox({ toast, initial }) {
  const { can } = useRole();
  const [convos, setConvos] = useState(DB.CONVOS);
  const [attention, setAttention] = useState('');
  const [selected, setSelected] = useState(initial || null);
  const [reply, setReply] = useState('');
  const [busy, setBusy] = useState(false);
  const [opened, setOpened] = useState({});   // chats showing their older messages
  const listed = convos.filter((x) => !attention || (x.reason && (x.reason.code === attention || (attention === 'unresolved' && x.reason.code !== 'signup'))));
  const c = convos.find((x) => x.msisdn === selected) || listed[0];

  if (!convos.length) {
    return (
      <div>
        <PageHead title="WhatsApp" sub="Conversation monitor — while a chat is with a human, the bot stays silent." />
        <Card><Empty text="No conversations yet — they appear as soon as users message the business number." /></Card>
      </div>
    );
  }

  const patch = (msisdn, p) => {
    const next = convos.map((x) => (x.msisdn === msisdn ? { ...x, ...p } : x));
    setConvos(next); DB.CONVOS = next;
  };

  const handover = async () => {
    setBusy(true);
    const r = await doAct(toast, '/wa/handover', { msisdn: c.msisdn, mode: 'human' });
    setBusy(false);
    if (r) { patch(c.msisdn, { status: 'human', aiEnabled: false, agent: 'You' }); toast('Bot paused — conversation handed to you (no audit entry — demo)'); }
  };
  const returnBot = async () => {
    setBusy(true);
    const r = await doAct(toast, '/wa/handover', { msisdn: c.msisdn, mode: 'bot' });
    setBusy(false);
    if (r) { patch(c.msisdn, { status: 'bot', aiEnabled: true, agent: null }); toast('Returned to bot (no audit entry — demo)'); }
  };
  const toggleAi = async (v) => {
    const r = await doAct(toast, '/wa/conv_ai', { msisdn: c.msisdn, enabled: v });
    if (r) { patch(c.msisdn, { aiEnabled: v }); toast('Conversation AI ' + (v ? 'enabled' : 'disabled') + ' (no audit entry — demo)'); }
  };
  const sendReply = async () => {
    if (!reply.trim() || busy) return;
    setBusy(true);
    const text = reply.trim();
    const r = await doAct(toast, '/wa/reply', { msisdn: c.msisdn, text });
    setBusy(false);
    if (r) {
      patch(c.msisdn, { msgs: [...c.msgs, { dir: 'out', text: '[Agent · You] ' + text, t: new Date(), agent: true }] });
      setReply(''); toast('Agent reply sent (no audit entry — demo)');
    }
  };

  const filterBy = async (value) => {
    if (reply.trim() && !window.confirm('Discard your draft to ' + (c.user === '(unlinked)' ? c.msisdn : c.user) + '?')) return;
    setReply(''); setSelected(null); setAttention(value);
  };
  const resolve = async (resolved) => {
    const r = await doAct(toast, '/wa/resolve', { msisdn: c.msisdn, resolved });
    if (r) {
      patch(c.msisdn, resolved ? { resolved, reason: null } : { resolved });
      setSelected(c.msisdn);
      toast(resolved ? 'Marked as resolved (no audit entry — demo)' : 'Reopened (no audit entry — demo)');
    }
  };
  const older = (c && c.older) || [];
  const msgs = c ? (opened[c.msisdn] ? [...older, ...c.msgs] : c.msgs) : [];
  const lastIn = c && [...c.msgs].reverse().find((m) => m.dir === 'in');
  const closed = !!c && (!lastIn || Date.now() - new Date(lastIn.t) > 86400000);
  const tag = (text) => <span className="flag-tag"><Icon name="alert" size={11} /> {text}</span>;

  return (
    <div>
      <PageHead title="WhatsApp" sub="Conversation monitor — while a chat is with a human, the bot stays silent." />
      <div className="list-filters" style={{ marginBottom: 14 }}>
        <div className="filter-grid" style={{ marginTop: 0 }}>
          <label>Needs attention
            <select value={attention} onChange={(e) => filterBy(e.target.value)}>
              <option value="">All</option>
              {Object.entries(ATTENTION).map(([value, text]) => <option key={value} value={value}>{text}</option>)}
            </select>
          </label>
        </div>
      </div>
      {c ? <div className="wa-layout">
        <div className="card convo-list">
          {listed.map((cv) => (
            <button key={cv.msisdn} className={'convo' + (cv.msisdn === c.msisdn ? ' on' : '')} onClick={() => { setSelected(cv.msisdn); setReply(''); }}>
              <span className="avatar">{cv.user === '(unlinked)' ? '?' : cv.user.split(' ').map((w) => w[0]).join('')}</span>
              <span className="convo-mid">
                <b>{cv.user}</b>
                <span className="dim sm">{cv.msisdn}</span>
                {cv.reason && <span className="convo-reason"><Badge v={REASON_TONE[cv.reason.code]}>{cv.reason.label}</Badge></span>}
              </span>
              <span className="convo-end">
                <Badge v={cv.status} />
                <span className="dim sm num">{cv.last ? DB.fmtT(cv.last) : '—'}</span>
              </span>
            </button>
          ))}
        </div>
        <div className="card chat-pane">
          <div className="chat-pane-head">
            <div style={{ display: 'flex', gap: 6, alignItems: 'center' }}>
              <b>{c.user}</b> <span className="dim">{c.msisdn}</span>
              {c.agent && <span className="dim sm">· with {c.agent}</span>}
              {c.reason && <Badge v={REASON_TONE[c.reason.code]}>{c.reason.label}</Badge>}
              {c.stopped && <Badge v="failed">Asked to stop</Badge>}
              {c.resolved && <Badge v="success">Resolved</Badge>}
              {c.resolved && c.status === 'human' && <Badge v="pending">Still with staff</Badge>}
            </div>
            <div style={{ display: 'flex', gap: 8, alignItems: 'center' }}>
              <span className="sm dim">AI</span>
              <Toggle on={c.aiEnabled} disabled={!can.wa || c.status === 'human'} label="conversation AI"
                onChange={toggleAi} />
              {c.status === 'human'
                ? <button className="btn ghost sm-btn" disabled={!can.wa || busy} onClick={returnBot}><Icon name="bot" size={14} /> Return to bot</button>
                : <button className="btn primary sm-btn" disabled={!can.wa || busy} onClick={handover}><Icon name="user" size={14} /> Take over</button>}
              {c.resolved
                ? <button className="btn ghost sm-btn" disabled={!can.wa} onClick={() => resolve(false)}><Icon name="refresh" size={14} /> Reopen</button>
                : <button className="btn ghost sm-btn" disabled={!can.wa} onClick={() => resolve(true)}><Icon name="check" size={14} /> Mark as resolved</button>}
            </div>
          </div>
          <div className="chat-find">
            <span className="dim sm">Showing {msgs.length} of {older.length + c.msgs.length} messages · WAT</span>
          </div>
          <div className="chat-scroll">
            {older.length > 0 && !opened[c.msisdn] && <button type="button" className="btn ghost sm-btn older"
              onClick={() => setOpened({ ...opened, [c.msisdn]: true })}>Load older messages</button>}
            {msgs.map((m, i) => (
              <div key={i} className={'bubble-row' + (m.dir === 'in' ? '' : ' out')}>
                <div className={'bubble' + (m.dir === 'in' ? ' in' : m.agent ? ' agent' : ' bot')}>
                  {m.media ? <i>{m.media}</i> : m.text}
                  {m.failed && tag('not delivered')}
                  {m.flagged && tag(m.dir === 'in' ? "didn't understand" : 'error')}
                  {m.intent && (
                    <div className="intent num">⚙ {JSON.stringify(m.intent)}</div>
                  )}
                </div>
              </div>
            ))}
          </div>
          {c.status === 'human' && closed && <div className="note warn" style={{ margin: '10px 16px 0' }}>
            <Icon name="alert" size={14} /> WhatsApp only lets us reply within 24 hours of the customer's last message.</div>}
          <div className="chat-input">
            {c.status === 'human' ? (
              <React.Fragment>
                <input value={reply} disabled={!can.wa || busy || closed} onChange={(e) => setReply(e.target.value)}
                  onKeyDown={(e) => e.key === 'Enter' && sendReply()} placeholder="Reply as agent…" />
                <button className="btn primary sm-btn" disabled={!can.wa || busy || closed} onClick={sendReply}><Icon name="send" size={14} /> {busy ? 'Sending…' : 'Send'}</button>
              </React.Fragment>
            ) : (
              <div className="dim sm" style={{ padding: '4px 2px' }}><Icon name="bot" size={13} /> Bot is handling this conversation. Take over to reply as an agent.</div>
            )}
          </div>
          {!can.wa && <p className="rbac-note" style={{ padding: '0 16px 12px' }}><Icon name="lock" size={13} /> Support or super admin only.</p>}
        </div>
      </div> : <Card><Empty text="No conversations match these filters." /></Card>}
    </div>
  );
}

// ================= AI PERFORMANCE =================
const dayName = (day) => day.toLocaleDateString('en-GB', { day: 'numeric', month: 'short' });

function AiPerformance() {
  const d = DB.AI_PERF;
  const k = d.kpis;
  const most = Math.max(...d.days.map((x) => x.handled));
  const total = d.routes.reduce((n, r) => n + r[1], 0);
  return (
    <div>
      <PageHead title="AI performance" sub="How the assistant answered customers in the last 7 days." />
      <div className="kpi-grid">
        <Kpi icon="chat" label="Messages handled" value={k.handled.toLocaleString()} />
        <Kpi icon="check" label="Understood" value={k.understood.toLocaleString()} note="Not counting no reply or AI unavailable" />
        <Kpi icon="alert" label="Didn't understand" value={k.unclear} note={k.unclear_pct + '% of messages · ' + k.repeat_customers + (k.repeat_customers === 1 ? ' customer' : ' customers') + ' more than once'} />
        <Kpi icon="refresh" label="Typical reply time" value={k.reply_median_s + ' s'} />
        <Kpi icon="pause" label="Slowest 5% take over" value={k.reply_p95_s + ' s'} />
        <Kpi icon="user" label="Handed to staff" value={k.handovers} />
        <Kpi icon="bot" label="AI unavailable" value={k.ai_unavailable} />
      </div>
      <div className="grid-2-1">
        <Card title="Messages per day" sub="The red part was not understood. A wrong answer still counts as understood.">
          <div className="bars">
            {d.days.map((x, i) => (
              <div className="bar-col" key={i} title={dayName(x.day) + ': ' + x.handled + ' handled, ' + x.unclear + " didn't understand"}>
                <div className="bar" style={{ height: (100 * x.handled / most) + '%', overflow: 'hidden' }}>
                  <div style={{ height: (100 * x.unclear / x.handled) + '%', background: '#E5766C' }}></div>
                </div>
              </div>
            ))}
          </div>
          <div className="bars-x"><span>{dayName(d.from)}</span><span>Most in a day: {most}</span><span>{dayName(d.to)}</span></div>
          <p className="dim sm" style={{ margin: '12px 0 0' }}>Reply time runs from when we receive a message to when we finish answering it.</p>
        </Card>
        <Card title="How messages were answered">
          <div className="prov-list">
            {d.routes.map(([label, count]) => (
              <div className="prov-row" key={label}><span>{label}</span><span className="num"><b>{Math.round(100 * count / total)}%</b> <span className="dim sm">{count}</span></span></div>
            ))}
          </div>
        </Card>
      </div>
      <div className="grid-2-1 even">
        <Card title="Top requests" sub="Requests are recorded for typed messages only, not for menu taps." pad={false}>
          <table className="tbl slim">
            <thead><tr><th>Request</th><th className="r">Times</th></tr></thead>
            <tbody>{d.requests.map(([label, count]) => <tr key={label}><td>{label}</td><td className="r num">{count}</td></tr>)}</tbody>
          </table>
        </Card>
        <Card title="Not understood" sub="Only phrases sent by two or more customers are shown." pad={false}>
          <table className="tbl slim">
            <thead><tr><th>Message</th><th className="r">Times</th><th className="r">Customers</th></tr></thead>
            <tbody>{d.phrases.map((p) => <tr key={p.text}><td>{p.text}</td><td className="r num">{p.times}</td><td className="r num">{p.customers}</td></tr>)}</tbody>
          </table>
        </Card>
      </div>
    </div>
  );
}

// ================= BROADCASTS =================
const BROADCAST_TEMPLATES = ['fx_rate_drop_alert', 'june_cashback_promo', 'maintenance_window', 'savings_rate_update'];

function Broadcasts({ toast }) {
  const { can } = useRole();
  const [rows, setRows] = useState(DB.BROADCASTS);
  const [cat, setCat] = useState('utility');
  const [tpl, setTpl] = useState(BROADCAST_TEMPLATES[0]);
  const [busy, setBusy] = useState(false);
  const [sel, setSel] = useState(null);          // selected broadcast (drawer)
  const [recipients, setRecipients] = useState(null);
  const k = DB.KPIS || {};
  const optedIn = k.wa_optin || 0, linked = k.wa_links || 0;

  const queue = async () => {
    setBusy(true);
    const r = await doAct(toast, '/wa/broadcast', { template_name: tpl, category: cat });
    setBusy(false);
    if (r && r.broadcast) {
      const next = [r.broadcast, ...rows];
      setRows(next); DB.BROADCASTS = next;
      toast('Broadcast sent — ' + r.broadcast.queued + ' queued, ' + r.broadcast.sent + ' delivered to provider (no audit entry — demo)');
    }
  };

  // Per-recipient delivery outcomes for one campaign.
  const open = async (b) => {
    setSel(b); setRecipients(null);
    const r = await doAct(toast, '/wa/broadcast_detail', { id: b.id });
    if (r) { setSel(r.broadcast); setRecipients(r.recipients || []); }
  };

  return (
    <div>
      <PageHead title="Broadcasts" sub="Template campaigns over WhatsApp. STOP / UNSUBSCRIBE flips marketing opt-in off automatically." />
      <div className="grid-2-1">
        <Card title="Campaigns" sub="Click a campaign for per-recipient outcomes" pad={false}>
          {rows.length ? (
            <table className="tbl">
              <thead><tr><th>Template</th><th>Category</th><th>Status</th><th className="r">Queued</th><th className="r">Delivered</th><th className="r">Read</th><th className="r">Failed</th></tr></thead>
              <tbody>
                {rows.map((b) => (
                  <tr key={b.id} className="click" onClick={() => open(b)}>
                    <td><b className="mono">{b.template}</b><div className="sm dim">{b.created} · {b.by}</div></td>
                    <td><Badge v={b.category === 'marketing' ? 'human' : 'bot'}>{b.category}</Badge></td>
                    <td><Badge v={b.status} /></td>
                    <td className="r num">{(b.queued || 0).toLocaleString()}</td>
                    <td className="r num">{(b.delivered || 0).toLocaleString()}</td>
                    <td className="r num">{(b.read || 0).toLocaleString()}</td>
                    <td className="r num">{(b.failed || 0).toLocaleString()}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          ) : <Empty text="No campaigns yet." />}
        </Card>
        <Card title="New broadcast" sub="Meta-approved templates only">
          <label className="f-label">Template</label>
          <select className="f-input" value={tpl} onChange={(e) => setTpl(e.target.value)}>
            {BROADCAST_TEMPLATES.map((t) => <option key={t} value={t}>{t}</option>)}
          </select>
          <label className="f-label">Category</label>
          <div className="chips" style={{ marginBottom: 4 }}>
            {['utility', 'marketing'].map((x) => <button key={x} className={'chip' + (cat === x ? ' on' : '')} onClick={() => setCat(x)}>{x}</button>)}
          </div>
          <div className={'note ' + (cat === 'marketing' ? 'warn' : '')}>
            {cat === 'marketing'
              ? <React.Fragment><Icon name="alert" size={14} /> Marketing reaches only the <b>{optedIn.toLocaleString()}</b> opted-in users.</React.Fragment>
              : <React.Fragment><Icon name="check" size={14} /> Utility reaches all <b>{linked.toLocaleString()}</b> linked numbers.</React.Fragment>}
          </div>
          <button className="btn primary w100" style={{ marginTop: 14 }} disabled={!can.broadcast || busy} onClick={queue}>
            <Icon name="megaphone" size={15} /> {busy ? 'Sending…' : 'Queue broadcast'}
          </button>
          {!can.broadcast && <p className="rbac-note"><Icon name="lock" size={13} /> Support or super admin only.</p>}
        </Card>
      </div>
      <Drawer open={!!sel} onClose={() => setSel(null)} title={sel ? sel.template : ''} width={520}>
        {sel && (
          <div>
            <div className="kv"><span>Category</span><Badge v={sel.category === 'marketing' ? 'human' : 'bot'}>{sel.category}</Badge></div>
            <div className="kv"><span>Sent by</span><b>{sel.by}</b></div>
            <div className="kv"><span>Counts</span><b className="num">{sel.queued} queued · {sel.delivered} delivered · {sel.read} read · {sel.failed} failed</b></div>
            <h4 className="drawer-sec">Recipients</h4>
            {recipients === null ? <p className="dim sm">Loading recipients…</p> : recipients.length ? (
              <table className="tbl">
                <thead><tr><th>User</th><th>Number</th><th>Status</th><th>Error</th></tr></thead>
                <tbody>
                  {recipients.map((r, i) => (
                    <tr key={i}>
                      <td><b>{r.user}</b></td>
                      <td className="mono sm dim">{r.msisdn}</td>
                      <td><Badge v={r.status} /></td>
                      <td className="dim sm">{r.error || '—'}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            ) : <Empty text="No recipients matched this campaign's segment." />}
          </div>
        )}
      </Drawer>
    </div>
  );
}

// ================= AI CONTROLS =================
function AiControls({ toast }) {
  const { can } = useRole();
  const initial = (DB.SETTINGS.find((s) => s.key === 'ai_enabled_global') || {}).value;
  const [global, setGlobal] = useState(String(initial) !== 'false');
  const intents = DB.CONVOS.flatMap((c) => c.msgs.filter((m) => m.intent).map((m) => ({ ...m, user: c.user, msisdn: c.msisdn })));

  // The one control in this bundle that bypassed doAct and called the staff API
  // directly — so the demo's AI kill switch flipped the real ai_enabled_global,
  // for every live WhatsApp user, from a page captioned "no action takes
  // effect". Local state only now; the live portal persists it to SystemSetting
  // through the audited endpoint.
  const setKill = (v) => {
    setGlobal(v);
    toast('Demo · ai_enabled_global = ' + v);
  };
  return (
    <div>
      <PageHead title="AI controls" sub="The model only proposes — validation, confirm and PIN still gate every movement." />
      <div className="grid-2-1">
        <Card title="Recent parsed intents" sub="Stored on each inbound message" pad={false}>
          {intents.length ? (
            <table className="tbl">
              <thead><tr><th>User</th><th>Message</th><th>Parsed intent</th><th className="r">Confidence</th></tr></thead>
              <tbody>
                {intents.map((m, i) => (
                  <tr key={i}>
                    <td><b>{m.user}</b><div className="sm dim">{m.msisdn}</div></td>
                    <td className="dim">“{m.text}”</td>
                    <td><span className="mono sm">{m.intent.intent}</span></td>
                    <td className="r num">{m.intent.confidence ? Math.round(m.intent.confidence * 100) + '%' : '—'}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          ) : <Empty text="No parsed intents yet — they appear when the AI layer handles free-form messages." />}
        </Card>
        <div style={{ display: 'grid', gap: 16, alignContent: 'start' }}>
          <Card title="Global kill switch" sub="SystemSetting · ai_enabled_global">
            <div className="kill">
              <div>
                <b>{global ? 'AI intent layer is ON' : 'AI intent layer is OFF'}</b>
                <p className="dim sm" style={{ margin: '4px 0 0' }}>{global ? 'Free-form text is mapped to intents by Claude (temp 0, tool calling).' : 'Channel is fully menu-driven. Keywords and numbered menus still work.'}</p>
              </div>
              <Toggle on={global} disabled={!can.ai} label="global AI"
                onChange={setKill} />
            </div>
            {!can.ai && <p className="rbac-note"><Icon name="lock" size={13} /> Super admin only.</p>}
          </Card>
          <Card title="How scoping works">
            <div className="rules">
              <div className="rule"><Icon name="check" size={15} /> AI runs only when global AND per-user AND per-conversation toggles are all on.</div>
              <div className="rule"><Icon name="check" size={15} /> Explicit keywords, menus and paste always run deterministically first.</div>
              <div className="rule"><Icon name="check" size={15} /> Handover to a human auto-disables AI for that conversation.</div>
            </div>
          </Card>
        </div>
      </div>
    </div>
  );
}

// ================= AUDIT LOG =================
function Audit({ toast }) {
  const [q, setQ] = useState('');
  const [serverRows, setServerRows] = useState(null);  // null = local snapshot
  const [searching, setSearching] = useState(false);
  const base = serverRows || DB.AUDIT;
  const rows = serverRows ? base : base.filter((a) => q === '' || (a.actor + a.action + a.target).toLowerCase().includes(q.toLowerCase()));

  // The bootstrap snapshot carries the newest 100 entries; this searches the
  // whole append-only log server-side.
  const searchAll = async () => {
    setSearching(true);
    const r = await doAct(toast, '/audit/search', { q });
    setSearching(false);
    if (r) {
      setServerRows((r.rows || []).map((a) => ({ ...a, t: new Date(a.t) })));
      toast((r.rows || []).length + ' audit entries matched in the demo fixture');
    }
  };
  return (
    <div>
      <PageHead title="Audit log" sub="Append-only. Every admin action and sensitive event, with before/after."
        right={
          <div style={{ display: 'flex', gap: 8, alignItems: 'center' }}>
            <SearchBox value={q} onChange={setQ} placeholder="Search actor, action…" />
            <button className="btn ghost sm-btn" disabled={searching} onClick={searchAll}>
              <Icon name="search" size={13} /> {searching ? 'Searching…' : 'Search full log'}
            </button>
            {serverRows && <button className="btn ghost sm-btn" onClick={() => setServerRows(null)}>Reset</button>}
          </div>
        } />
      <Card pad={false}>
        {rows.length ? (
          <table className="tbl">
            <thead><tr><th>Actor</th><th>Action</th><th>Target</th><th>Before → After</th><th className="r">When</th></tr></thead>
            <tbody>
              {rows.map((a, i) => (
                <tr key={i}>
                  <td><b>{a.actor}</b><div className="sm dim">{a.role}</div></td>
                  <td><span className="mono sm">{a.action}</span></td>
                  <td className="dim">{a.target}</td>
                  <td><span className="mono sm dim">{JSON.stringify(a.before)} → {JSON.stringify(a.after)}</span></td>
                  <td className="r dim num">{DB.fmtT(a.t)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        ) : <Empty text="No audit entries match." />}
      </Card>
    </div>
  );
}

// ================= SETTINGS & TEAM =================
function Settings({ toast }) {
  const { can } = useRole();
  return (
    <div>
      <PageHead title="Settings & team" sub="Runtime configuration and role-based access." />
      <div className="grid-2-1">
        <Card title="System settings" sub="SystemSetting key/value — money-sensitive keys change via their own audited endpoints" pad={false}>
          <table className="tbl">
            <thead><tr><th>Key</th><th>Value</th><th>Description</th></tr></thead>
            <tbody>
              {DB.SETTINGS.map((s) => (
                <tr key={s.key}>
                  <td><span className="mono sm">{s.key}</span></td>
                  <td><b className="num">{s.value}</b></td>
                  <td className="dim sm">{s.desc}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </Card>
        <Card title="Team" sub={DB.TEAM.length + ' member' + (DB.TEAM.length === 1 ? '' : 's')}>
          {DB.TEAM.map((m) => (
            <div key={m.email} className="kv tight">
              <span><b>{m.name}</b> <em className="dim sm">{m.email}</em></span>
              <Badge v={m.role === 'super_admin' ? 'success' : m.role === 'finance' ? 'human' : m.role === 'support' ? 'bot' : 'draft'}>{m.role}</Badge>
            </div>
          ))}
          <p className="dim sm" style={{ marginTop: 12 }}>
            <Icon name="lock" size={13} /> Staff accounts and role groups (finance / support / read_only) are managed in Django admin.
          </p>
        </Card>
      </div>
      <Card title="Role permissions" sub="What each role can do — enforced server-side on every endpoint" pad={false}>
        <table className="tbl">
          <thead><tr><th>Permission</th>{ROLES.map((r) => <th key={r} className="r">{r}</th>)}</tr></thead>
          <tbody>
            {DB.PERMS.map((p) => (
              <tr key={p.perm}>
                <td>{p.perm}</td>
                {ROLES.map((r) => (
                  <td key={r} className="r">{p[r] ? <span className="perm yes"><Icon name="check" size={14} /></span> : <span className="perm no"><Icon name="x" size={13} /></span>}</td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </Card>
    </div>
  );
}

Object.assign(window, { WaInbox, AiPerformance, Broadcasts, AiControls, Audit, Settings });

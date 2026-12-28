// Zitch Admin — views B: WhatsApp inbox, Broadcasts, AI controls, Audit log, Settings (live)
const { useState: useStateB, useEffect: useEffectB, useLayoutEffect: useLayoutEffectB, useRef: useRefB } = React;
const DB = window.ZADM;

// ================= WHATSAPP INBOX =================
// Badge colour for why a chat needs attention.
const REASON_TONE = { staff: 'pending', error: 'failed', unclear: 'failed', no_reply: 'failed', signup: 'none' };
function ReasonBadge({ reason }) {
  return reason ? <Badge v={REASON_TONE[reason.code]}>{reason.label}</Badge> : null;
}

function WaInbox({ toast, revision, initial }) {
  const list = usePortalList('inbox', revision, undefined, undefined, initial);
  // The open chat stays open through refreshes and the agent's own actions, even
  // once it leaves the filtered list. Only a click, or a new filter, search or
  // page, changes it: a reply must never reach a different customer.
  const [held, setHeld] = useStateB(null);
  const draftRef = useRefB(null);   // who an unsent reply is addressed to
  const convos = list.rows;
  const listed = held && convos.find((x) => x.msisdn === held.msisdn);
  const c = listed || held || convos[0];
  useEffectB(() => { if (c && c !== held) setHeld(c); }, [c, held]);

  const change = async (apply) => {
    if (draftRef.current) {
      const discard = await confirmAction({
        title: 'Discard your draft to ' + draftRef.current + '?', confirmLabel: 'Discard', danger: true,
      });
      if (!discard) return;
      draftRef.current = null;
    }
    setHeld(null);
    apply();
  };
  const guarded = {
    ...list,
    update: (patch, delay) => change(() => list.update(patch, delay)),
    reset: () => change(list.reset),
    resize: (value) => change(() => list.resize(value)),
    go: (n) => change(() => list.go(n)),
  };
  const f = list.fields;
  const days = (list.data && list.data.window_days) || 30;
  const oldest = new Date(Date.now() + 3600000 - days * 86400000).toISOString().slice(0, 10);
  const beyond = f.attention && ((f.from && f.from < oldest) || (f.to && f.to < oldest));
  return (
    <div>
      <PageHead title="WhatsApp" sub="Search conversations by customer or phone. Dates filter last activity." />
      <ListFilters list={guarded} search="Name, WhatsApp number or #ID…" dates="Active" choices={{
        attention: ['Needs attention', { unresolved: 'Unresolved', staff: 'Waiting for staff', unclear: "Didn't understand", error: 'Error', no_reply: 'No reply', signup: 'Sign-up not finished' }],
        status: ['Handled by', { bot: 'Bot', human: 'Human', paused: 'Paused' }],
        link: ['Account', { linked: 'Linked', unlinked: 'Unlinked' }],
        ai: ['Chat AI switch', { on: 'On', off: 'Off' }],
      }} />
      {beyond && <p className="dim sm" style={{ margin: '8px 0 0' }}>Reasons cover the last {days} days.</p>}
      <ListPager list={guarded} />
      {c ? <div className="wa-layout">
        <div className="card convo-list">
          {convos.map((cv) => (
            <button key={cv.msisdn} aria-pressed={cv.msisdn === c.msisdn} className={'convo' + (cv.msisdn === c.msisdn ? ' on' : '')}
              onClick={() => setHeld(cv)}>
              <span className="avatar">{cv.user === '(unlinked)' ? '?' : initials(cv.user)}</span>
              <span className="convo-mid">
                <b>{cv.user}</b>
                <span className="dim sm">{cv.msisdn}</span>
                {cv.reason && <span className="convo-reason"><ReasonBadge reason={cv.reason} /></span>}
              </span>
              <span className="convo-end">
                <Badge v={cv.status} />
                <span className="dim sm num" title={watTime(cv.last) + ' WAT'}>{DB.fmtT(cv.last)}</span>
              </span>
            </button>
          ))}
          {!convos.length && !list.busy && <div className="dim sm" style={{ padding: 12 }}>No conversations match these filters.</div>}
        </div>
        <ChatPane key={c.msisdn} c={c} refresh={list.data} toast={toast} reload={list.reload} draftRef={draftRef}
          left={!list.busy && !list.error && !listed} />
      </div> : !list.busy && !list.error && <Card><Empty text="No conversations match these filters." /></Card>}
    </div>
  );
}

// Newer and older pages of one chat, put together by message id and in order.
function mergeMessages(have, got) {
  const byId = new Map(have.map((m) => [m.id, m]));
  got.forEach((m) => byId.set(m.id, m));
  return Array.from(byId.values()).sort((a, b) => (new Date(a.t) - new Date(b.t)) || a.id - b.id);
}

function MessageTags({ m }) {
  const tag = (text) => <span className="flag-tag"><Icon name="alert" size={11} /> {text}</span>;
  return <React.Fragment>
    {!m.delivered && tag('not delivered')}
    {m.flagged && tag(m.dir === 'in' ? "didn't understand" : 'error')}
  </React.Fragment>;
}

// A fresh pane per number prevents a late response or an unsent draft from
// being displayed or sent to the next customer. Poll only the selected thread.
function ChatPane({ c, refresh, toast, reload, draftRef, left }) {
  const { can } = useRole();
  const [msgs, setMsgs] = useStateB([]);
  const [chat, setChat] = useStateB(null);   // the chat's own current row
  const [total, setTotal] = useStateB(0);
  const [hasMore, setHasMore] = useStateB(false);
  const [loadingOlder, setLoadingOlder] = useStateB(false);
  const [tick, setTick] = useStateB(0);
  const [threadBusy, setThreadBusy] = useStateB(true);
  const [threadError, setThreadError] = useStateB('');
  const [reply, setReply] = useStateB('');
  const [sending, setSending] = useStateB(false);
  const [messageQuery, setMessageQuery] = useStateB('');
  const scrollRef = useRefB(null);
  const shown = useRefB([]);      // the messages on screen
  const query = useRefB('');      // which search they belong to
  const anchor = useRefB(null);   // distance from the bottom while adding older ones
  const newest = useRefB(null);
  const row = chat || c;

  const show = (next) => { shown.current = next; setMsgs(next); };

  // Reloads on every list refresh and after every action, and by itself every
  // 20 seconds, because a filtered list refreshes less often than that.
  useEffectB(() => {
    let disposed = false;
    let again;
    const load = async () => {
      try {
        const r = await ZAPI.thread(c.msisdn, messageQuery);
        if (disposed) return;
        const got = r.msgs || [];
        const have = shown.current;
        // Keep older pages already loaded, unless the newest page no longer
        // reaches them (a tab left hidden): a gap must not be hidden.
        const joined = have.length && (!r.has_more || got.some((m) => have.some((x) => x.id === m.id)));
        if (!joined) setHasMore(!!r.has_more);
        show(joined ? mergeMessages(have, got) : got);
        setTotal(r.total || 0);
        setChat(r.chat || null);
        setThreadError('');
      } catch (e) {
        if (!disposed) setThreadError(e.message);
      }
      if (disposed) return;
      setThreadBusy(false);
      again = setTimeout(() => { if (document.hidden) again = setTimeout(load, 20000); else setTick((n) => n + 1); }, 20000);
    };
    const timer = setTimeout(load, messageQuery && !shown.current.length ? 280 : 0);
    return () => { disposed = true; clearTimeout(timer); clearTimeout(again); };
  }, [c.msisdn, messageQuery, refresh, tick]);

  useLayoutEffectB(() => {
    const el = scrollRef.current;
    const last = msgs.length ? msgs[msgs.length - 1].id : null;
    if (el && anchor.current !== null) el.scrollTop = el.scrollHeight - anchor.current;
    else if (el && last !== newest.current) el.scrollTop = el.scrollHeight;
    anchor.current = null;
    newest.current = last;
  }, [msgs]);

  const loadOlder = async () => {
    const asked = messageQuery;
    setLoadingOlder(true);
    try {
      const r = await ZAPI.thread(c.msisdn, asked, shown.current[0].id);
      if (query.current === asked) {
        const el = scrollRef.current;
        anchor.current = el ? el.scrollHeight - el.scrollTop : null;
        show(mergeMessages(shown.current, r.msgs || []));
        setHasMore(!!r.has_more);
        setTotal(r.total || 0);
      }
    } catch (e) { toast('⚠ ' + e.message); }
    setLoadingOlder(false);
  };

  // WaInbox asks before a filter or search throws an unsent reply away.
  const name = row.user === '(unlinked)' ? row.msisdn : row.user;
  useEffectB(() => { draftRef.current = reply.trim() ? name : null; }, [reply, name]);
  useEffectB(() => () => { draftRef.current = null; }, []);

  const act = async (fn, msg) => {
    try { await fn(); toast(msg); setTick((n) => n + 1); reload(); } catch (e) { toast('⚠ ' + e.message); }
  };
  const sendReply = async () => {
    const text = reply.trim();
    if (!text || sending || closed) return;
    setSending(true);
    try {
      await ZAPI.reply(c.msisdn, text);
      setReply('');            // cleared only once it is sent, so a failure keeps the draft
      toast('Agent reply sent (audit logged)');
      setTick((n) => n + 1);
      reload();
    } catch (e) { toast('⚠ ' + e.message); }
    setSending(false);
  };
  // WhatsApp refuses a free-form reply more than a day after the customer wrote.
  const closed = !!chat && !(chat.last_in && Date.now() - new Date(chat.last_in) < 86400000);
  const resolve = () => act(() => ZAPI.convResolve(c.msisdn, true, msgs[msgs.length - 1].id), 'Marked as resolved (audit logged)');
  const reopen = () => act(() => ZAPI.convResolve(c.msisdn, false), 'Reopened (audit logged)');

  return (
        <div className="card chat-pane">
          <div className="chat-pane-head">
            <div style={{ display: 'flex', gap: 6, alignItems: 'center' }}>
              <b>{row.user}</b> <span className="dim">{row.msisdn}</span>
              {row.agent && <span className="dim sm">· with {row.agent}</span>}
              <ReasonBadge reason={row.reason} />
              {row.stopped && <Badge v="failed">Asked to stop</Badge>}
              {row.resolved && <Badge v="success">Resolved</Badge>}
              {row.resolved && row.status === 'human' && <Badge v="pending">Still with staff</Badge>}
            </div>
            <div style={{ display: 'flex', gap: 8, alignItems: 'center' }}>
              <span className="sm dim">AI</span>
              <Toggle on={row.aiEnabled} disabled={!can.wa || row.status === 'human'} label="conversation AI"
                onChange={(v) => act(() => ZAPI.convAi(c.msisdn, v), 'Conversation AI ' + (v ? 'enabled' : 'disabled') + ' (audit logged)')} />
              {row.status === 'human'
                ? <button className="btn ghost sm-btn" disabled={!can.wa} onClick={() => act(() => ZAPI.returnBot(c.msisdn), 'Returned to bot (audit logged)')}><Icon name="bot" size={14} /> Return to bot</button>
                : <button className="btn primary sm-btn" disabled={!can.wa} onClick={() => act(() => ZAPI.handover(c.msisdn), 'Bot paused — conversation handed to you (audit logged)')}><Icon name="user" size={14} /> Take over</button>}
              {row.resolved
                ? <button className="btn ghost sm-btn" disabled={!can.wa} onClick={reopen}><Icon name="refresh" size={14} /> Reopen</button>
                : <button className="btn ghost sm-btn" disabled={!can.wa || !chat || !msgs.length || !!messageQuery} onClick={resolve}
                    title={messageQuery ? 'Clear the search first' : undefined}><Icon name="check" size={14} /> Mark as resolved</button>}
            </div>
          </div>
          <div className="chat-find">
            <SearchBox placeholder="Search this conversation…" value={messageQuery} busy={threadBusy}
              onChange={(v) => { query.current = v; newest.current = null; setMessageQuery(v); show([]); setHasMore(false); setThreadBusy(true); setThreadError(''); }} />
            <span className="dim sm">{msgs.length
              ? 'Showing ' + msgs.length.toLocaleString() + ' of ' + total.toLocaleString() + (messageQuery ? ' matches' : ' messages') + ' · WAT'
              : 'WAT'}</span>
          </div>
          {left && <div className="chat-left dim sm">This chat no longer matches your filters.</div>}
          <div className="chat-scroll" ref={scrollRef}>
            {threadError && <div role="alert" className="list-error">{threadError}
              <button className="btn ghost sm-btn" onClick={() => setTick((n) => n + 1)}>Retry</button></div>}
            {hasMore && msgs.length > 0 && <button type="button" className="btn ghost sm-btn older" disabled={loadingOlder} onClick={loadOlder}>
              {loadingOlder ? 'Loading older messages…' : 'Load older messages'}</button>}
            {!hasMore && !messageQuery && msgs.length > 0 && <div className="dim sm" style={{ textAlign: 'center' }}>Start of the conversation</div>}
            {threadBusy && !msgs.length && <div className="dim sm" style={{ textAlign: 'center', padding: 20 }}>Loading messages…</div>}
            {!threadError && !threadBusy && !msgs.length && <div className="dim sm" style={{ textAlign: 'center', padding: 20 }}>{messageQuery ? 'No matching messages.' : 'No messages yet.'}</div>}
            {msgs.map((m) => (
              <div key={m.id} data-id={m.id} className={'bubble-row' + (m.dir === 'in' ? '' : ' out')}>
                <div className={'bubble' + (m.dir === 'in' ? ' in' : m.agent ? ' agent' : ' bot')}>
                  {m.media
                    ? <React.Fragment><i>{m.media}</i> {m.text.replace(/^\[(audio|image)\]/, '')}</React.Fragment>
                    : m.text}
                  <div className="chat-time">{watTime(m.t)}</div>
                  <MessageTags m={m} />
                  {m.intent && (
                    <div className="intent num">⚙ {JSON.stringify(m.intent)}</div>
                  )}
                </div>
              </div>
            ))}
          </div>
          {row.status === 'human' && closed && <div className="note warn" style={{ margin: '10px 16px 0' }}>
            <Icon name="alert" size={14} /> WhatsApp only lets us reply within 24 hours of the customer's last message.</div>}
          <div className="chat-input">
            {row.status === 'human' ? (
              <React.Fragment>
                <input value={reply} disabled={!can.wa || sending || closed} maxLength={4096} onChange={(e) => setReply(e.target.value)}
                  onKeyDown={(e) => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); sendReply(); } }}
                  placeholder="Reply as agent…" aria-label="Reply as agent" />
                <button className="btn primary sm-btn" disabled={!can.wa || sending || closed || !reply.trim()} onClick={sendReply}>
                  <Icon name="send" size={14} /> {sending ? 'Sending…' : 'Send'}
                </button>
              </React.Fragment>
            ) : (
              <div className="dim sm" style={{ padding: '4px 2px' }}><Icon name="bot" size={13} /> Bot is handling this conversation. Take over to reply as an agent.</div>
            )}
          </div>
          {!can.wa && <p className="rbac-note" style={{ padding: '0 16px 12px' }}><Icon name="lock" size={13} /> Support or super admin only.</p>}
        </div>
  );
}

// ================= AI PERFORMANCE =================
const inSeconds = (s) => (s === null || s === undefined ? '—' : s < 60 ? s + ' s' : (s / 60).toFixed(1) + ' min');
const inMs = (ms) => (ms === null || ms === undefined ? '—' : inSeconds(Math.round(ms / 100) / 10));
const dayName = (day) => new Date(day + 'T12:00:00Z').toLocaleDateString('en-GB', { day: 'numeric', month: 'short', timeZone: 'UTC' });

function AiPerformance({ revision }) {
  const list = usePortalList('ai-performance', revision);
  const d = list.data;
  const k = d && d.kpis;
  const most = d ? Math.max(1, ...d.days.map((x) => x.handled)) : 1;
  return (
    <div>
      <PageHead title="AI performance" sub="How the assistant answered customers. Last 7 days unless you choose dates, up to 31." />
      <ListFilters list={list} search="Search requests…" choices={{}} />
      {list.error && <ListPager list={list} />}
      {!d && list.busy && <ViewLoader text="Loading AI performance…" />}
      {d && <div style={{ marginTop: 16 }}>
        <div className="kpi-grid">
          <Kpi icon="chat" label="Messages handled" value={k.handled.toLocaleString()} />
          <Kpi icon="check" label="Understood" value={k.understood.toLocaleString()} delta="Not counting no reply or AI unavailable" />
          <Kpi icon="alert" label="Didn't understand" value={k.unclear.toLocaleString()} delta={k.unclear_pct + '% of messages · ' + k.repeat_customers + (k.repeat_customers === 1 ? ' customer' : ' customers') + ' more than once'} />
          <Kpi icon="refresh" label="Typical reply time" value={inSeconds(k.reply_median_s)} />
          <Kpi icon="pause" label="Slowest 5% take over" value={inSeconds(k.reply_p95_s)} />
          <Kpi icon="user" label="Handed to staff" value={k.handovers.toLocaleString()} />
          <Kpi icon="bot" label="AI unavailable" value={k.ai_unavailable.toLocaleString()} />
        </div>
        {!k.handled ? <Card><Empty text="No messages in these dates." /></Card> : <React.Fragment>
          <div className="grid-2-1">
            <Card title="Messages per day" sub="The red part was not understood. A wrong answer still counts as understood.">
              <div className="bars">
                {d.days.map((x) => (
                  <div className="bar-col" key={x.day} title={dayName(x.day) + ': ' + x.handled + ' handled, ' + x.unclear + " didn't understand, typical reply " + inSeconds(x.median_s) + ', ' + x.handovers + ' handed to staff'}>
                    {x.handled > 0 && <div className="bar" style={{ height: (100 * x.handled / most) + '%', overflow: 'hidden' }}>
                      <div style={{ height: (100 * x.unclear / x.handled) + '%', background: '#E5766C' }}></div>
                    </div>}
                  </div>
                ))}
              </div>
              <div className="bars-x"><span>{dayName(d.from)}</span><span>Most in a day: {most.toLocaleString()}</span><span>{dayName(d.to)}</span></div>
              <p className="dim sm" style={{ margin: '12px 0 0' }}>Reply time runs from when we receive a message to when we finish answering it.</p>
            </Card>
            <Card title="How messages were answered">
              <div className="prov-list">
                {d.routes.share.map((r) => (
                  <div className="prov-row" key={r.route}><span>{r.label}</span><span className="num"><b>{r.pct}%</b> <span className="dim sm">{r.count.toLocaleString()}</span></span></div>
                ))}
                <div className="prov-row"><span>Typical AI model time</span><b className="num">{inMs(d.routes.model_median_ms)}</b></div>
                <div className="prov-row"><span>Typical wait before we start</span><b className="num">{inMs(d.routes.queue_median_ms)}</b></div>
              </div>
              {d.routes.routes_since && <p className="dim sm" style={{ margin: '12px 0 0' }}>Route and model time are recorded from {dayName(d.routes.routes_since)}.</p>}
            </Card>
          </div>
          <div className="grid-2-1 even">
            <div>
              <Card title="Top requests" sub="Requests are recorded for typed messages only, not for menu taps." pad={false}>
                {list.rows.length ? <table className="tbl slim">
                  <thead><tr><th>Request</th><th className="r">Times</th></tr></thead>
                  <tbody>{list.rows.map((r) => <tr key={r.name}><td>{r.label}</td><td className="r num">{r.count.toLocaleString()}</td></tr>)}</tbody>
                </table> : <Empty text="No requests match." />}
              </Card>
              <ListPager list={list} bottom />
            </div>
            <Card title="Not understood" sub="Only phrases sent by two or more customers are shown." pad={false}>
              {d.phrases.length ? <table className="tbl slim">
                <thead><tr><th>Message</th><th className="r">Times</th><th className="r">Customers</th></tr></thead>
                <tbody>{d.phrases.map((p) => <tr key={p.text}><td style={{ overflowWrap: 'anywhere' }}>{p.text}</td><td className="r num">{p.times}</td><td className="r num">{p.customers}</td></tr>)}</tbody>
              </table> : <Empty text="Nothing to show." />}
            </Card>
          </div>
        </React.Fragment>}
      </div>}
    </div>
  );
}

// ================= BROADCASTS =================
function Broadcasts({ toast, refresh, revision }) {
  const list = usePortalList('broadcasts', revision);
  const { can } = useRole();
  const [cat, setCat] = useStateB('utility');
  const [tpl, setTpl] = useStateB('');
  const [busy, setBusy] = useStateB(false);
  const { opted_in: optedIn = 0, linked = 0 } = list.data || {};
  const pending = (DB.APPROVALS || []).filter((r) => r.action === 'whatsapp.broadcast');
  const queue = async () => {
    setBusy(true);
    try {
      const r = await ZAPI.broadcast(tpl.trim(), cat);
      toast('Broadcast approval request #' + r.approval_id + ' created — a different operator must approve it');
      setTpl(''); refresh();
    } catch (e) { toast('⚠ ' + e.message); }
    setBusy(false);
  };
  const decide = async (id, approve) => {
    const row = pending.find((r) => r.id === id) || { payload: {} };
    const p = row.payload || {};
    const reach = p.category === 'marketing' ? optedIn : linked;
    const ok = await confirmAction(approve
      ? { title: 'Approve broadcast #' + id + '?', body: 'Template “' + (p.template_name || '?') + '” goes out to about ' + reach.toLocaleString() + ' WhatsApp number(s). Sent messages cannot be recalled.', confirmLabel: 'Approve and send' }
      : { title: 'Reject broadcast #' + id + '?', body: 'Nothing is sent.', confirmLabel: 'Reject', danger: true });
    if (!ok) return;
    setBusy(true);
    try {
      const result = await ZAPI.approvalDecide(id, approve, approve ? 'Campaign checked' : 'Campaign rejected');
      const out = (result && result.result) || {};
      if (!approve) {
        toast('Campaign rejected');
      } else if (result.status !== 'executed') {
        toast('⚠ Campaign #' + id + ' was not sent (' + result.status + ')' + (out.error ? ': ' + out.error : ''));
      } else if (out.queued === 0) {
        toast('⚠ Campaign approved, but no one is eligible to receive it, so nothing was sent');
      } else {
        toast('Campaign approved and queued for ' + (out.queued != null ? out.queued.toLocaleString() + ' number(s)' : 'delivery'));
      }
      await refresh();
    } catch (e) { toast('⚠ ' + e.message); }
    setBusy(false);
  };
  return (
    <div>
      <PageHead title="Broadcasts" sub="Template campaigns over WhatsApp. STOP / UNSUBSCRIBE flips marketing opt-in off automatically." />
      <ListFilters list={list} search="Template or sender…" dates="Created" choices={{
        status: ['Status', { draft: 'Draft', queued: 'Queued', sending: 'Sending', done: 'Done' }],
        category: ['Category', { utility: 'Utility', marketing: 'Marketing', authentication: 'Authentication' }],
      }} />
      <ListPager list={list} />
      <div className="grid-2-1">
        <Card style={{ minWidth: 0, overflowX: 'auto' }} title="Campaigns" pad={false}>
          {list.rows.length ? (
            <table className="tbl">
              <thead><tr><th>Template</th><th>Category</th><th>Status</th><th className="r">Queued</th><th className="r">Delivered</th><th className="r">Read</th><th className="r">Failed</th><th className="r">Unknown</th></tr></thead>
              <tbody>
                {list.rows.map((b) => (
                  <tr key={b.id}>
                    <td><b className="mono">{b.template}</b><div className="sm dim">{b.created} · {b.by}</div></td>
                    <td><Badge v={b.category === 'marketing' ? 'human' : 'bot'}>{b.category}</Badge></td>
                    <td><Badge v={b.status} /></td>
                    <td className="r num">{(b.queued || 0).toLocaleString()}</td>
                    <td className="r num">{(b.delivered || 0).toLocaleString()}</td>
                    <td className="r num">{(b.read || 0).toLocaleString()}</td>
                    <td className="r num">{(b.failed || 0).toLocaleString()}</td>
                    <td className="r num">{(b.unknown || 0).toLocaleString()}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          ) : !list.busy && !list.error && <Empty text="No campaigns match." />}
        </Card>
        <Card title="New broadcast" sub="Meta-approved templates only">
          <label className="f-label">Template name</label>
          <input className="f-input" value={tpl} onChange={(e) => setTpl(e.target.value)} placeholder="e.g. fx_rate_drop_alert" />
          <label className="f-label">Category</label>
          <div className="chips" style={{ marginBottom: 4 }}>
            {['utility', 'marketing'].map((x) => <button key={x} className={'chip' + (cat === x ? ' on' : '')} onClick={() => setCat(x)}>{x}</button>)}
          </div>
          <div className={'note ' + (cat === 'marketing' ? 'warn' : '')}>
            {cat === 'marketing'
              ? <React.Fragment><Icon name="alert" size={14} /> Marketing reaches only the <b>{optedIn.toLocaleString()}</b> opted-in users.</React.Fragment>
              : <React.Fragment><Icon name="check" size={14} /> Utility reaches all <b>{linked.toLocaleString()}</b> linked numbers.</React.Fragment>}
          </div>
          <button className="btn primary w100" style={{ marginTop: 14 }} disabled={!list.data || !can.broadcast || !tpl.trim() || busy} onClick={queue}>
            <Icon name="megaphone" size={15} /> {busy ? 'Sending…' : 'Queue broadcast'}
          </button>
          {!can.broadcast && <p className="rbac-note"><Icon name="lock" size={13} /> Support or super admin only.</p>}
        </Card>
      </div>
      <ListPager list={list} bottom />
      <div style={{ marginTop: 16 }}>
        <Card title="Pending approvals" sub="A campaign can only be approved by a different broadcast operator" pad={false}>
          {pending.length ? (
            <table className="tbl">
              <thead><tr><th>Request</th><th>Template</th><th>Category</th><th>Requested by</th><th></th></tr></thead>
              <tbody>{pending.map((r) => (
                <tr key={r.id}>
                  <td className="mono">#{r.id}</td>
                  <td className="mono">{(r.payload || {}).template_name || '—'}</td>
                  <td>{(r.payload || {}).category || '—'}</td>
                  <td>{r.requested_by}{r.is_own_request ? ' (you)' : ''}</td>
                  <td className="r">
                    <button className="btn ghost sm-btn" disabled={!list.data || busy || !r.can_decide} onClick={() => decide(r.id, false)}>Reject</button>{' '}
                    <button className="btn primary sm-btn" disabled={!list.data || busy || !r.can_decide} onClick={() => decide(r.id, true)}>Approve</button>
                  </td>
                </tr>
              ))}</tbody>
            </table>
          ) : <Empty text="No campaigns are waiting for your role." />}
        </Card>
      </div>
    </div>
  );
}

// ================= AI CONTROLS =================
function AiControls({ toast, refresh }) {
  const { can } = useRole();
  const toggle = async (v) => {
    const ok = await confirmAction(v
      ? { title: 'Turn the AI intent layer on?', body: 'Free-form messages from customers who opted in will be read by the configured model.', confirmLabel: 'Turn on' }
      : { title: 'Turn the AI intent layer off for everyone?', body: 'Every conversation falls back to keywords and numbered menus until it is switched back on.', confirmLabel: 'Turn off', danger: true });
    if (!ok) return;
    try { await ZAPI.aiGlobal(v); toast('ai_enabled_global = ' + v + ' (audit logged)'); refresh(); }
    catch (e) { toast('⚠ ' + e.message); }
  };
  const on = DB.AI.enabled;
  const cfgNow = DB.AI_CFG || {};
  const configured = DB.AI.configured != null ? DB.AI.configured : cfgNow.configured;
  const providerLabel = DB.AI.provider_label
    || ((cfgNow.providers || []).find((p) => p.id === cfgNow.provider) || {}).label;
  const modelLabel = [providerLabel, DB.AI.model || cfgNow.model].filter(Boolean).join(' · ');
  // Four scopes gate the AI and only two are knowable from here, so the page
  // says which of those two is blocking rather than leaving an operator to
  // guess why a switch reading ON produces no intents.
  const blocker = !configured
    ? { text: 'No model key saved — nothing can parse a sentence yet. Add one under Model provider.', tone: 'warn' }
    : !on
      ? { text: 'A key is installed but the kill switch is off, so every message goes down the deterministic path.', tone: 'warn' }
      : (DB.AI.consented === 0 && DB.AI.linked > 0)
        ? { text: 'Key installed and the switch is on, but none of your ' + DB.AI.linked + ' linked customers have opted in yet — free-form text goes to a third-party model, so each customer grants that themselves by replying “ai on” in the chat.', tone: 'warn' }
        : { text: 'Key installed, switch on, ' + (DB.AI.consented || 0) + ' of ' + (DB.AI.linked || 0) + ' linked customers opted in (they reply “ai on”). Handover disables it per conversation.', tone: 'ok' };
  return (
    <div>
      <PageHead title="AI controls" sub="The model only proposes — validation, confirm and PIN still gate every movement." />
      <div className={'note ' + blocker.tone} style={{ margin: '0 0 16px' }}>
        <Icon name={blocker.tone === 'ok' ? 'check' : 'lock'} size={14} /> <span>{blocker.text}</span>
      </div>
      <div className="grid-2-1">
        <Card title="Recent parsed intents" sub="Stored on each inbound message" pad={false}>
          {(DB.AI.intents || []).length ? (
            <table className="tbl">
              <thead><tr><th>Number</th><th>Message</th><th>Parsed intent</th><th className="r">When</th></tr></thead>
              <tbody>
                {(DB.AI.intents || []).map((m, i) => (
                  <tr key={i}>
                    <td className="mono sm">{m.msisdn}</td>
                    <td className="dim">“{m.text}”</td>
                    <td><span className="mono sm">{(m.intent && (m.intent.name || m.intent.intent)) || '—'}</span></td>
                    <td className="r dim num">{DB.fmtT(m.t)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          ) : <Empty text="No parsed intents yet — they appear when the AI layer routes a free-form message." />}
        </Card>
        <div style={{ display: 'grid', gap: 16, alignContent: 'start' }}>
          <Card title="Global kill switch" sub="SystemSetting · ai_enabled_global">
            <div className="kill">
              <div>
                <b>{on ? 'AI intent layer is ON' : 'AI intent layer is OFF'}</b>
                <p className="dim sm" style={{ margin: '4px 0 0' }}>{on ? 'Free-form text is mapped to intents by ' + (modelLabel || 'the configured model') + ' through tool calling.' : 'Channel is fully menu-driven. Keywords and numbered menus still work.'}</p>
              </div>
              <Toggle on={on} disabled={!can.ai} label="global AI" onChange={toggle} />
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
          <ModelProviderCard toast={toast} refresh={refresh} />
        </div>
      </div>
    </div>
  );
}

// ---- model provider: which LLM reads the customer's sentence -------------- //
function ModelProviderCard({ toast, refresh }) {
  const { can } = useRole();
  const cfg = DB.AI_CFG || {};
  const [provider, setProvider] = useStateB(cfg.provider || 'anthropic');
  const [model, setModel] = useStateB(cfg.model || '');
  const [baseUrl, setBaseUrl] = useStateB(cfg.base_url || '');
  const [apiKey, setApiKey] = useStateB('');
  const [busy, setBusy] = useStateB(false);

  if (cfg.denied) {
    return (
      <Card title="Model provider">
        <p className="rbac-note"><Icon name="lock" size={13} /> Super admin only.</p>
      </Card>
    );
  }
  if (cfg.failed) {
    return (
      <Card title="Model provider">
        <p className="rbac-note"><Icon name="alert" size={13} /> Could not load the model settings: {cfg.message}. Refresh to try again.</p>
      </Card>
    );
  }
  const spec = (cfg.providers || []).find((p) => p.id === provider) || {};
  const pick = (id) => {
    setProvider(id);
    const s = (cfg.providers || []).find((p) => p.id === id) || {};
    // Follow the provider's own default rather than carrying the previous
    // provider's model name across, which would never be a valid id.
    setModel(s.default_model || '');
    setBaseUrl(s.base_url || '');
  };
  const save = async () => {
    setBusy(true);
    try {
      // api_key is sent only when the operator typed a new one — the server
      // keeps the existing key otherwise, so editing a model never wipes it.
      const body = { provider, model, base_url: baseUrl };
      if (apiKey) body.api_key = apiKey;
      await ZAPI.aiConfigSave(body);
      setApiKey('');
      toast('Model provider saved (audit logged)');
      refresh();
    } catch (e) { toast('⚠ ' + e.message); }
    setBusy(false);
  };
  const test = async () => {
    setBusy(true);
    try { const r = await ZAPI.aiTest(); toast((r.success ? '✅ ' : '⚠ ') + r.message); }
    catch (e) { toast('⚠ ' + e.message); }
    setBusy(false);
  };

  return (
    <Card title="Model provider" sub="Which LLM reads the customer's sentence. Swapping it cannot change what the platform will do — the router still validates every intent.">
      <div className="form-rows">
        <label className="fr">
          <span>Provider</span>
          <select value={provider} disabled={!can.settings} onChange={(e) => pick(e.target.value)}>
            {(cfg.providers || []).map((p) => <option key={p.id} value={p.id}>{p.label}</option>)}
          </select>
        </label>
        <label className="fr">
          <span>Model</span>
          <input value={model} disabled={!can.settings} placeholder={spec.default_model || 'model id'}
                 onChange={(e) => setModel(e.target.value)} />
        </label>
        {spec.needs_base_url && (
          <label className="fr">
            <span>Base URL</span>
            <input value={baseUrl} disabled={!can.settings} placeholder="https://…/v1"
                   onChange={(e) => setBaseUrl(e.target.value)} />
          </label>
        )}
        <label className="fr">
          <span>API key</span>
          <input type="password" value={apiKey} disabled={!can.settings} autoComplete="new-password"
                 placeholder={cfg.api_key_masked ? `${cfg.api_key_masked} — leave blank to keep` : 'paste the provider key'}
                 onChange={(e) => setApiKey(e.target.value)} />
        </label>
      </div>
      <p className="dim sm" style={{ margin: '10px 0 0' }}>
        Stored encrypted; never shown again after saving.
        {spec.key_url ? <> <a href={spec.key_url} target="_blank" rel="noreferrer noopener">Get a key ↗</a></> : null}
      </p>
      <div style={{ display: 'flex', gap: 8, marginTop: 12 }}>
        <button className="btn" disabled={!can.settings || busy} onClick={save}>Save</button>
        <button className="btn ghost" disabled={!can.settings || busy} onClick={test}>Test connection</button>
      </div>
      {!cfg.configured && <p className="rbac-note" style={{ marginTop: 10 }}>
        <Icon name="lock" size={13} /> Not configured — the channel is fully deterministic until a key is saved.
      </p>}
      {!can.settings && <p className="rbac-note"><Icon name="lock" size={13} /> Super admin only.</p>}
      <VoiceNotes cfg={cfg} can={can} toast={toast} refresh={refresh} />
    </Card>
  );
}

// Voice notes need speech-to-text. OpenAI and Groq have it; Claude does not, so
// a Claude line gets a second, voice-only key here.
function VoiceNotes({ cfg, can, toast, refresh }) {
  const [vProvider, setVProvider] = useStateB(cfg.voice_provider || 'groq');
  const [vKey, setVKey] = useStateB('');
  const [vBusy, setVBusy] = useStateB(false);
  const vSpec = (cfg.voice_providers || []).find((p) => p.id === vProvider) || {};
  const saveVoice = async (off) => {
    if (off && !(await confirmAction({ title: 'Turn voice notes off?',
      body: 'Customers who send a voice note will be asked to type instead.', confirmLabel: 'Turn off', danger: true }))) return;
    setVBusy(true);
    try {
      const body = { provider: off ? '' : vProvider };
      if (!off && vKey) body.api_key = vKey;
      const r = await ZAPI.aiVoiceSave(body);
      setVKey('');
      toast(r.voice_on ? `Voice notes on via ${r.voice_label} (audit logged)` : 'Voice notes off (audit logged)');
      refresh();
    } catch (e) { toast('⚠ ' + e.message); }
    setVBusy(false);
  };
  return (
    <div style={{ borderTop: '1px solid var(--line)', marginTop: 16, paddingTop: 14 }}>
      <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
        <b>Voice notes</b>
        <Badge v={cfg.voice_on ? 'active' : 'paused'}>{cfg.voice_on ? `On · ${cfg.voice_label}` : 'Off'}</Badge>
      </div>
      {cfg.voice_via_main ? (
        <p className="dim sm" style={{ margin: '6px 0 0' }}>Transcribed by the provider above.</p>
      ) : (
        <>
          <p className="dim sm" style={{ margin: '6px 0 10px' }}>
            The provider above can't listen to audio. Add a speech-to-text key so customers can send voice notes.
          </p>
          <div className="form-rows">
            <label className="fr">
              <span>Speech-to-text</span>
              <select value={vProvider} disabled={!can.settings} onChange={(e) => setVProvider(e.target.value)}>
                {(cfg.voice_providers || []).map((p) => <option key={p.id} value={p.id}>{p.label}</option>)}
              </select>
            </label>
            <label className="fr">
              <span>API key</span>
              <input type="password" value={vKey} disabled={!can.settings} autoComplete="new-password"
                     placeholder={cfg.voice_key_masked && cfg.voice_provider === vProvider ? `${cfg.voice_key_masked} — leave blank to keep` : 'paste the speech-to-text key'}
                     onChange={(e) => setVKey(e.target.value)} />
            </label>
          </div>
          <p className="dim sm" style={{ margin: '8px 0 0' }}>
            Stored encrypted.
            {vSpec.key_url ? <> <a href={vSpec.key_url} target="_blank" rel="noreferrer noopener">Get a key ↗</a></> : null}
          </p>
          <div style={{ display: 'flex', gap: 8, marginTop: 10 }}>
            <button className="btn" disabled={!can.settings || vBusy} onClick={() => saveVoice(false)}>Save voice key</button>
            {cfg.voice_provider && <button className="btn ghost" disabled={!can.settings || vBusy} onClick={() => saveVoice(true)}>Turn off</button>}
          </div>
        </>
      )}
    </div>
  );
}

// ================= AUDIT LOG =================
function Audit({ revision }) {
  const list = usePortalList('audit', revision);
  const { rows } = list;
  return (
    <div>
      <PageHead title="Audit log" sub="Admin actions and sensitive events, with before and after values." />
      <ListFilters list={list} search="Actor, action or target…" choices={{
        actor: ['Actor type', { admin: 'Admin', user: 'User', system: 'System' }],
      }} />
      <ListPager list={list} />
      <Card pad={false} style={{ overflowX: 'auto' }}>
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
                  <td className="r dim num">{watTime(a.t)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        ) : !list.error && !list.busy && <Empty text="No audit entries match." />}
      </Card>
      <ListPager list={list} bottom />
    </div>
  );
}

// ---- one settings row: editable where the value is a plain number or flag --- //
function SettingRow({ s, toast, refresh }) {
  const { can } = useRole();
  const [val, setVal] = useStateB(s.value);
  const [busy, setBusy] = useStateB(false);
  const save = async () => {
    setBusy(true);
    try { await ZAPI.settingSave(s.key, String(val).trim()); toast(s.key + ' saved (audit logged)'); refresh(); }
    catch (e) { toast('\u26a0 ' + e.message); }
    setBusy(false);
  };
  return (
    <tr>
      <td><span className="mono sm">{s.key}</span></td>
      <td>
        {s.secret
          // Encrypted is not the same as safe to display: it is still credential
          // material on a screen that gets shared.
          ? <span className="dim mono sm" title="Hidden — stored encrypted, never shown">••••••••</span>
          : s.editable && can.settings
            ? <span style={{ display: 'flex', gap: 6 }}>
                <input className="f-input mono sm" value={val} style={{ width: 84, padding: '6px 10px' }} aria-label={s.key}
                       onChange={(e) => setVal(e.target.value)}
                       onKeyDown={(e) => { if (e.key === 'Enter' && String(val).trim() !== String(s.value)) save(); }} />
                <button className="btn ghost sm-btn" disabled={busy || String(val).trim() === String(s.value)} onClick={save}>{busy ? 'Saving…' : 'Save'}</button>
              </span>
            : <b className="num">{s.value || '—'}</b>}
      </td>
      <td className="dim sm">{s.desc}</td>
    </tr>
  );
}

// ================= SETTINGS & TEAM =================
function Settings({ toast, refresh }) {
  return (
    <div>
      <PageHead title="Settings & team" sub="Runtime configuration and role-based access." />
      <div className="grid-2-1">
        <Card title="System settings" sub="SystemSetting key/value — money-sensitive keys change via their own audited endpoints" pad={false}>
          <table className="tbl">
            <thead><tr><th>Key</th><th>Value</th><th>Description</th></tr></thead>
            <tbody>
              {DB.SETTINGS.map((s) => (
                <SettingRow key={s.key} s={s} toast={toast} refresh={refresh} />
              ))}
            </tbody>
          </table>
        </Card>
        <Card title="Team" sub={(DB.TEAM || []).length + ' member(s)'}>
          {DB.TEAM.map((m) => (
            <div key={m.email} className="kv tight">
              <span><b>{m.name}</b> <em className="dim sm">{m.email}</em></span>
              <Badge v={m.role === 'super_admin' ? 'success' : m.role === 'finance' ? 'human' : m.role === 'support' ? 'bot' : 'draft'}>{String(m.role || '').replace('_', ' ')}</Badge>
            </div>
          ))}
          <div className="note" style={{ marginTop: 12 }}><Icon name="lock" size={14} /> Staff accounts and role groups are managed in Django admin.</div>
        </Card>
      </div>
      <div className="stack">
      <OperatorMfaCard />
      <DjangoAdminCard />
      <Card title="Role permissions" sub="Enforced server-side on every endpoint" pad={false}>
        <table className="tbl">
          <thead><tr><th>Permission</th>{DB.ROLES.map((r) => <th key={r} className="r">{r.replace('_', ' ')}</th>)}</tr></thead>
          <tbody>
            {DB.PERMS.map((p) => (
              <tr key={p.perm}>
                <td>{p.perm}</td>
                {DB.ROLES.map((r) => (
                  <td key={r} className="r">{p[r] ? <span className="perm yes"><Icon name="check" size={14} /></span> : <span className="perm no"><Icon name="x" size={13} /></span>}</td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </Card>
      </div>
    </div>
  );
}

function OperatorMfaCard() {
  const [status, setStatus] = useStateB(null);
  const [secret, setSecret] = useStateB('');
  const [code, setCode] = useStateB('');
  const [busy, setBusy] = useStateB(false);
  const [message, setMessage] = useStateB('');

  useEffectB(() => {
    let active = true;
    ZAPI.call('mfa').then((value) => { if (active) setStatus(value); })
      .catch((error) => { if (active) setMessage(error.message); });
    return () => { active = false; };
  }, []);

  const enroll = async () => {
    setBusy(true);
    setMessage('');
    try {
      const result = await ZAPI.call('mfa-enroll');
      setSecret(result.secret);
    } catch (error) { setMessage(error.message); }
    finally { setBusy(false); }
  };

  const confirm = async (event) => {
    event.preventDefault();
    setBusy(true);
    setMessage('');
    try {
      await ZAPI.call('mfa-confirm', { code });
      setSecret('');
      setCode('');
      setStatus((value) => ({ ...value, enrolled: true }));
    } catch (error) { setMessage(error.message); }
    finally { setBusy(false); }
  };

  return (
    <Card title="Two-factor authentication">
      {status?.enrolled && <p>Authenticator sign-in is on for your account.</p>}
      {status?.email_code && <p>Each sign-in asks for a 6-digit code emailed to <b>{status.email_to}</b>. You can set up an authenticator app instead, and its code then replaces the email.</p>}
      {status && !status.enrolled && !secret && (
        <button className="btn primary" type="button" disabled={busy} onClick={enroll}>Set up authenticator</button>
      )}
      {secret && <form onSubmit={confirm}>
        <p>Add a time-based entry for Zitch in your authenticator using this setup key.</p>
        <p><code>{secret}</code></p>
        <label className="f-label" htmlFor="ops-mfa-enroll-code">Authenticator code</label>
        <input id="ops-mfa-enroll-code" className="f-input" inputMode="numeric" autoComplete="one-time-code"
          maxLength={6} value={code} onChange={(event) => setCode(event.target.value.replace(/\D/g, ''))} />
        <button className="btn primary" disabled={busy || code.length !== 6}>Confirm setup</button>
      </form>}
      {message && <p role="alert">{message}</p>}
    </Card>
  );
}

// ---- Django admin: the escape hatch for the long tail ------------------- //
function DjangoAdminCard() {
  const d = DB.DJANGO_ADMIN || {};
  return (
    <Card title="Django admin"
          sub="The portal owns the daily workflows; this is the full model surface for everything else. Opens in a new tab.">
      {d.available ? (
        <div className="admin-links">
          {(d.sections || []).map((sec) => (
            <a key={sec.url} href={sec.url} target="_blank" rel="noreferrer noopener">{sec.label} ↗</a>
          ))}
        </div>
      ) : (
        <p className="rbac-note"><Icon name="lock" size={13} /> {d.message || 'Restricted to superusers.'}</p>
      )}
    </Card>
  );
}

Object.assign(window, { WaInbox, AiPerformance, Broadcasts, AiControls, Audit, Settings });

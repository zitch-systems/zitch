// Zitch Admin — views C: KYC queue, Products (Loans / Fixed Save / Cards), Providers & recon (live)
const { useState: useStateC } = React;
const DC = window.ZADM;

// ================= KYC QUEUE =================
function KycQueue({ toast, revision }) {
  const { can } = useRole();
  const checks = (it) => {
    const list = (it.pending_checks && it.pending_checks.length) ? it.pending_checks : [it.type];
    return list.map((c) => String(c || '').toUpperCase()).join(' and ');
  };
  const list = usePortalList('kyc-queue', revision);
  const items = list.rows;
  const [busyId, setBusyId] = useStateC(null);
  const act = async (it) => {
    const ok = await confirmAction({
      title: 'Clear ' + (it.user || 'this customer') + "'s unverified " + checks(it) + '?',
      body: 'Every unverified detail listed is discarded and the customer has to submit again through the secure flow. Their tier does not change.',
      confirmLabel: 'Clear submission', danger: true,
    });
    if (!ok) return;
    setBusyId(it.id);
    try {
      await ZAPI.kycReview(it.id, false);
      list.reload();
      toast('Cleared unverified submission for ' + it.user + ' (audit logged)');
    } catch (e) { toast('⚠ ' + e.message); }
    setBusyId(null);
  };
  return (
    <div>
      <PageHead title="KYC follow-up" sub="Verification must finish through the customer's secure flow. Staff can clear an unverified submission so the customer can retry." />
      <ListFilters list={list} dates="Joined" search="Name, phone, email or #ID…" choices={{
        check: ['Unverified', { bvn: 'BVN', nin: 'NIN' }],
        tier: ['Tier', { 1: 'Tier 1', 2: 'Tier 2', 3: 'Tier 3' }],
      }} />
      <ListPager list={list} />
      <Card pad={false} style={{ overflowX: 'auto' }}>
        {items.length ? (
          <table className="tbl">
            <thead><tr><th>User</th><th>Unverified</th><th>Tier now</th><th>Verification state</th><th className="r">Joined</th><th className="r">Action</th></tr></thead>
            <tbody>
              {items.map((it) => (
                <tr key={it.id}>
                  <td><div className="u-cell"><span className="avatar">{initials(it.user)}</span><div><b>{it.user}</b><div className="dim sm">#{it.id}</div></div></div></td>
                  <td><Badge v={it.type}>{checks(it)}</Badge></td>
                  <td className="num">Tier {it.tier}</td>
                  <td className="dim">{it.note}</td>
                  <td className="r dim num">{DC.fmtT(it.submitted)}</td>
                  <td className="r">
                    <div style={{ display: 'flex', gap: 8, justifyContent: 'flex-end' }}>
                      <button className="btn danger sm-btn" disabled={!can.users || busyId === it.id} onClick={() => act(it)}>{busyId === it.id ? 'Clearing…' : 'Clear submission'}</button>
                    </div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        ) : !list.busy && !list.error && <Empty text="No pending submissions match." />}
      </Card>
      <ListPager list={list} bottom />
      {!can.users && <p className="rbac-note"><Icon name="lock" size={13} /> Finance or super admin only.</p>}
    </div>
  );
}

// ================= PRODUCTS: LOANS / SAVINGS / CARDS =================
function Products({ toast, refresh }) {
  const { can } = useRole();
  const [tab, setTab] = useStateC('loans');
  const [reminding, setReminding] = useStateC(null);
  const remind = async (l) => {
    if (reminding) return;
    const ok = await confirmAction({
      title: 'Send a repayment reminder to ' + (l.user || 'the borrower') + '?',
      body: 'Zitch sends it on WhatsApp. It only arrives if they have messaged Zitch in the last 24 hours.',
      confirmLabel: 'Send reminder',
    });
    if (!ok) return;
    setReminding(l.id);
    try { await ZAPI.loanRemind(l.id); toast('Repayment reminder sent to ' + l.user + ' via WhatsApp (audit logged)'); }
    catch (e) { toast('⚠ ' + e.message); }
    finally { setReminding(null); }
  };
  const freeze = async (c) => {
    const freezing = c.status !== 'frozen';
    const ok = await confirmAction(freezing
      ? { title: 'Freeze card ···· ' + c.last4 + '?', body: (c.user || 'The holder') + "'s card will decline every payment until it is unfrozen.", confirmLabel: 'Freeze card', danger: true }
      : { title: 'Unfreeze card ···· ' + c.last4 + '?', body: 'The card can be used for payments again.', confirmLabel: 'Unfreeze card' });
    if (!ok) return;
    try {
      const r = await ZAPI.cardAction(c.id, freezing ? 'frozen' : 'active');
      toast('Card ····' + c.last4 + ' now ' + r.status + ' (audit logged)'); refresh();
    } catch (e) { toast('⚠ ' + e.message); refresh(); }
  };
  const sweep = async () => {
    const ok = await confirmAction({
      title: 'Run the maturity sweep now?',
      body: (DC.MATURED_DUE || 0) + ' matured plan(s) will be paid out to customer wallets. Plans already paid are skipped.',
      confirmLabel: 'Pay out matured plans',
    });
    if (!ok) return;
    try { const r = await ZAPI.runMaturities(); toast('Maturity sweep complete — ' + r.paid_out + ' plan(s) paid out (audit logged)'); refresh(); }
    catch (e) { toast('⚠ ' + e.message); }
  };
  const outstanding = (DC.LOANS || []).reduce((s, l) => s + (l.status !== 'repaid' ? l.outstanding : 0), 0);
  const overdue = (DC.LOANS || []).filter((l) => l.status === 'overdue').length;
  return (
    <div>
      <PageHead title="Products" sub="Loans, Fixed Save maturities and virtual cards." />
      <div className="chips">
        {[['loans', 'Loans'], ['savings', 'Fixed Save'], ['cards', 'Cards']].map(([k, l]) => (
          <button key={k} className={'chip' + (tab === k ? ' on' : '')} onClick={() => setTab(k)}>{l}</button>
        ))}
      </div>

      {tab === 'loans' && (
        <Card title="Loan book" sub={DC.fmtN(outstanding, 'NGN') + ' outstanding · ' + overdue + ' overdue'} pad={false}>
          {DC.LOANS.length ? (
            <table className="tbl">
              <thead><tr><th>Loan</th><th>Borrower</th><th className="r">Principal</th><th>Tenor</th><th>Due</th><th className="r">Outstanding</th><th>Status</th><th className="r">Action</th></tr></thead>
              <tbody>
                {DC.LOANS.map((l) => (
                  <tr key={l.id}>
                    <td className="mono">{l.id}</td>
                    <td><b>{l.user}</b></td>
                    <td className="r num">{DC.fmtN(l.amt, 'NGN')}</td>
                    <td className="dim">{l.tenor}</td>
                    <td className="dim">{l.due}</td>
                    <td className="r num">{l.outstanding ? DC.fmtN(l.outstanding, 'NGN') : '—'}</td>
                    <td><Badge v={l.status === 'active' ? 'human' : l.status === 'overdue' ? 'failed' : 'success'}>{l.status}</Badge></td>
                    <td className="r">
                      {l.status === 'overdue' && <button className="btn ghost sm-btn" disabled={!can.money || reminding === l.id} onClick={() => remind(l)}>{reminding === l.id ? 'Sending…' : 'Send reminder'}</button>}
                      {l.status !== 'overdue' && <span className="dim sm">repays in-app</span>}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          ) : <Empty text="No loans yet." />}
        </Card>
      )}

      {tab === 'savings' && (
        <div className="grid-2-1">
          <Card title="Fixed Save plans" sub="Matured plans settle on access; the sweep pays out the rest" pad={false}>
            {DC.SAVINGS.length ? (
              <table className="tbl">
                <thead><tr><th>Plan</th><th>Saver</th><th className="r">Principal</th><th>Rate</th><th>Maturity</th><th className="r">Payout</th><th>Status</th></tr></thead>
                <tbody>
                  {DC.SAVINGS.map((s) => (
                    <tr key={s.id}>
                      <td className="mono">{s.id}</td>
                      <td><b>{s.user}</b></td>
                      <td className="r num">{DC.fmtN(s.principal, 'NGN')}</td>
                      <td className="dim">{s.rate}</td>
                      <td className="dim">{s.maturity}</td>
                      <td className="r num">{DC.fmtN(s.payout, 'NGN')}</td>
                      <td><Badge v={s.status === 'matured' ? 'pending' : s.status === 'active' ? 'human' : 'success'}>{s.status}</Badge></td>
                    </tr>
                  ))}
                </tbody>
              </table>
            ) : <Empty text="No Fixed Save plans yet." />}
          </Card>
          <Card title="Maturity sweep" sub="run_maturities — idempotent per plan">
            <p className="dim sm" style={{ margin: '0 0 14px', lineHeight: 1.6 }}>
              {DC.MATURED_DUE
                ? DC.MATURED_DUE + ' matured plan(s) awaiting payout. The nightly cron also runs this — overlapping runs never double-pay.'
                : 'No matured plans awaiting payout. The nightly cron keeps this clear; the button is safe to run anytime.'}
            </p>
            <button className="btn primary w100" disabled={!can.money} onClick={sweep}><Icon name="check" size={15} /> Run maturities sweep</button>
            {!can.money && <p className="rbac-note"><Icon name="lock" size={13} /> Finance or super admin only.</p>}
          </Card>
        </div>
      )}

      {tab === 'cards' && (
        <Card title="Virtual cards" sub="Funded from the Zitch wallet" pad={false}>
          {DC.CARDS.length ? (
            <table className="tbl">
              <thead><tr><th>Card</th><th>Holder</th><th className="r">Balance</th><th>Status</th><th className="r">Action</th></tr></thead>
              <tbody>
                {DC.CARDS.map((c) => (
                  <tr key={c.id}>
                    <td className="mono">···· {c.last4} <span className="dim sm">{c.cur}</span></td>
                    <td><b>{c.user}</b></td>
                    <td className="r num">{DC.fmtN(c.bal, c.cur)}</td>
                    <td><Badge v={c.status} /></td>
                    <td className="r">
                      <button className={'btn sm-btn ' + (c.status === 'frozen' ? 'primary' : 'danger')} disabled={!can.users} onClick={() => freeze(c)}>
                        {c.status === 'frozen' ? 'Unfreeze' : 'Freeze'}
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          ) : <Empty text="No virtual cards yet." />}
        </Card>
      )}
    </div>
  );
}

// ================= PROVIDERS & RECONCILIATION =================
function Recon({ toast, refresh }) {
  const { can } = useRole();
  const reconRows = (DC.RECON && DC.RECON.rows) || [];
  const webhooks = (DC.RECON && DC.RECON.webhooks) || [];
  const runs = reconRows.filter((r) => String(r.action || '').startsWith('recon.'));
  const [running, setRunning] = useStateC(false);
  const runNow = async () => {
    const ok = await confirmAction({
      title: 'Run VTU reconciliation now?',
      body: 'Pending airtime, data and bill purchases are requeried with the provider. Each one settles or refunds exactly as the scheduled job would.',
      confirmLabel: 'Run reconciliation',
    });
    if (!ok) return;
    setRunning(true);
    try { const r = await ZAPI.runRecon(); toast('Reconciliation done — ' + r.settled + ' transaction(s) settled (audit logged)'); refresh(); }
    catch (e) { toast('⚠ ' + e.message); }
    setRunning(false);
  };
  return (
    <div>
      <PageHead title="Providers & recon" sub="Webhook deliveries, reconciliation runs, and integration health." />
      <div className="grid-2-1">
        <Card title="Webhook log" sub="Inbound callbacks, including the ones we refused" pad={false}>
          {webhooks.length ? (
            <table className="tbl">
              <thead><tr><th>Source</th><th>Result</th><th>Reference</th><th>Check</th><th className="r">When</th></tr></thead>
              <tbody>
                {webhooks.map((w, i) => (
                  <tr key={i}>
                    <td><b>{w.source || '—'}</b></td>
                    <td><span className="mono sm">{w.action || w.outcome || '—'}</span></td>
                    <td className="mono sm dim">{w.reference || '—'}</td>
                    <td>{w.verified
                      ? <Badge v="success">verified</Badge>
                      : <Badge v="failed">{String(w.outcome || 'refused').replace(/_/g, ' ')}</Badge>}</td>
                    <td className="r dim num">{DC.fmtT(w.t)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          ) : <Empty text="No webhook deliveries recorded yet." />}
        </Card>
        <div style={{ display: 'grid', gap: 16, alignContent: 'start' }}>
          <Card title="Reconciliation runs" sub="Cron + on-demand; all idempotent">
            {runs.length ? runs.map((r, i) => (
              <div key={i} className="kv tight">
                <span><b className="mono sm">{r.action}</b><em className="dim sm"> · {DC.fmtT(r.t)}</em></span>
                <span className="num sm">{JSON.stringify(r.after)}</span>
              </div>
            )) : <p className="dim sm" style={{ margin: 0 }}>No runs recorded yet — the crons log here from now on.</p>}
            <button className="btn ghost w100" style={{ marginTop: 12 }} disabled={!can.money || running} onClick={runNow}>{running ? 'Running…' : 'Run VTU reconciliation now'}</button>
            {!can.money && <p className="rbac-note"><Icon name="lock" size={13} /> Finance or super admin only.</p>}
          </Card>
          <Card title="Provider health">
            <div className="prov-list">
              {(DC.PROVIDERS || []).map((p) => (
                <div key={p.name} className="prov-row">
                  <div><div className="prov-name">{p.name}</div><div className="prov-role">{p.role}</div></div>
                  <div style={{ textAlign: 'right' }}><Badge v={p.status} /><div className="prov-up num">{p.uptime}</div></div>
                </div>
              ))}
            </div>
          </Card>
        </div>
      </div>
      <ReconEvidence toast={toast} />
    </div>
  );
}

// Read-only bank-versus-ledger evidence for one wallet: the same redacted report as
// `manage.py reconciliation_evidence`. It reads the bank and changes nothing.
function ReconEvidence({ toast }) {
  const { can } = useRole();
  const [who, setWho] = useStateC('');
  const [days, setDays] = useStateC(90);
  const [busy, setBusy] = useStateC(false);
  const [report, setReport] = useStateC(null);
  const fetchIt = async () => {
    const customer = String(who).trim();
    if (!customer || customer.length > 254) return toast('⚠ Enter a user id, phone number or email');
    setBusy(true);
    try { setReport((await ZAPI.reconEvidence(customer, Number(days))).report); }
    catch (e) { toast('⚠ ' + e.message); }
    setBusy(false);
  };
  const copy = async () => {
    try { await navigator.clipboard.writeText(JSON.stringify(report, null, 2)); toast('Evidence copied'); }
    catch (e) { toast('⚠ Copy failed — select the text below instead'); }
  };
  const money = (v) => (v === null || v === undefined || v === '') ? '—' : '₦' + v;
  const r = report || {};
  const cp = r.current_checkpoint || null;
  return (
    <div style={{ marginTop: 16 }}>
      <Card title="Bank vs ledger evidence" sub="Read-only. Reads the bank for one customer's wallet and changes nothing. Bank references are fingerprints, with no names or account numbers. The customer's own ledger entries for the same days are listed below them.">
        <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', alignItems: 'center' }}>
          <input className="f-input" style={{ maxWidth: 260, margin: 0 }} maxLength={254} placeholder="User id, phone or email" value={who} onChange={(e) => setWho(e.target.value)} onKeyDown={(e) => { if (e.key === 'Enter' && !busy && can.money) fetchIt(); }} />
          <select className="f-input" style={{ maxWidth: 140, margin: 0 }} value={days} onChange={(e) => setDays(Number(e.target.value))}>
            {[7, 14, 30, 60, 90].map((d) => <option key={d} value={d}>Last {d} days</option>)}
          </select>
          <button className="btn primary" disabled={!can.money || busy} onClick={fetchIt}>{busy ? 'Reading the bank (up to a minute)…' : 'Fetch evidence'}</button>
          {report && <button className="btn ghost" onClick={copy}>Copy JSON</button>}
        </div>
        {!can.money && <p className="rbac-note"><Icon name="lock" size={13} /> Finance or super admin only.</p>}
        {report && (
          <div style={{ marginTop: 12 }}>
            <div className="kv"><span>Customer</span><b>user #{r.user_id}{r.matched_by ? ' · found by ' + r.matched_by.replace('_', ' ') : ''}</b></div>
            <div className="kv"><span>Status</span><b className="mono">{r.status}</b></div>
            <div className="kv"><span>Ledger balance</span><b className="num">{money(r.ledger_balance)}</b></div>
            <div className="kv"><span>Stored balance</span><b className="num">{money(r.stored_balance)}</b></div>
            <div className="kv"><span>Bank available balance</span><b className="num">{money(r.bank_available_balance)}</b></div>
            <div className="kv"><span>Ledger minus bank</span><b className="num">{money(r.ledger_minus_bank_available)}</b></div>
            {cp && <div className="kv"><span>Opening balance review</span><b>{cp.opening_review_required ? 'required' : 'not required'}{cp.covered_through ? ' · history to ' + cp.covered_through : ''}</b></div>}
            {r.from && <div className="kv"><span>Window</span><b className="mono">{r.from} → {r.to}{r.bank_history_range_complete === false ? ' (incomplete)' : ''}</b></div>}
            {r.history_time_budget_exhausted && <p className="rbac-note"><Icon name="alert" size={13} /> The bank was slow, so its history from {r.history_unread_from} was not read. Try a shorter period.</p>}
            {!!(r.bank_totals || []).length && (
              <table className="tbl" style={{ marginTop: 8 }}>
                <thead><tr><th>Bank</th><th>Status</th><th className="r">Count</th><th className="r">Amount</th></tr></thead>
                <tbody>{r.bank_totals.map((t, i) => (
                  <tr key={'bt-' + i}><td>{t.direction}</td><td>{t.status}</td><td className="r num">{t.count}</td><td className="r num">{money(t.amount)}</td></tr>
                ))}</tbody>
              </table>
            )}
            {!!(r.bank_debit_observations || []).length && (
              <table className="tbl" style={{ marginTop: 8 }}>
                <thead><tr><th>Date</th><th className="r">Bank debit</th><th>Kind</th><th>Matches in ledger</th><th>Ledger status</th></tr></thead>
                <tbody>{r.bank_debit_observations.map((o, i) => (
                  <tr key={'obs-' + i}>
                    <td className="mono sm">{o.date}</td>
                    <td className="r num">{money(o.amount)}</td>
                    <td>{o.category_hint}</td>
                    <td>{o.exact_reference_matches ? o.exact_reference_matches + ' by reference' : o.same_amount_matches ? o.same_amount_matches + ' by amount' : <Badge v="flagged">none</Badge>}</td>
                    <td className="sm">{(o.ledger_statuses || []).join(', ') || '—'}</td>
                  </tr>
                ))}</tbody>
              </table>
            )}
            {Array.isArray(r.ledger_entries) && (
              <div style={{ marginTop: 8 }}>
                <div className="sm dim">Ledger entries in this window ({r.ledger_entries.length}{r.ledger_entries_truncated ? ', newest shown' : ''})</div>
                {r.ledger_entries.length ? (
                  <table className="tbl" style={{ marginTop: 4 }}>
                    <thead><tr><th>Date</th><th>Reference</th><th>What</th><th>Kind</th><th className="r">Amount</th><th>Status</th></tr></thead>
                    <tbody>{r.ledger_entries.map((t, i) => (
                      <tr key={'le-' + i}>
                        <td className="mono sm" title={t.created}>{t.date}</td>
                        <td className="mono sm">{t.reference}</td>
                        <td className="sm">{t.service}</td>
                        <td>{t.category}</td>
                        <td className="r num">{(t.direction === 'out' ? '−' : '+') + money(t.amount)}</td>
                        <td className="sm">{t.status}</td>
                      </tr>
                    ))}</tbody>
                  </table>
                ) : <p className="sm dim">None.</p>}
              </div>
            )}
            <p className="sm dim">{r.limitation}</p>
            <pre className="mono sm" style={{ whiteSpace: 'pre-wrap', wordBreak: 'break-word', maxHeight: 280, overflow: 'auto', margin: 0 }}>{JSON.stringify(report, null, 2)}</pre>
          </div>
        )}
      </Card>
    </div>
  );
}

Object.assign(window, { KycQueue, Products, Recon });

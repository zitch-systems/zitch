// Zitch Admin — views A: Overview, Users & KYC, Transactions, FX & Treasury (live)
const { useState } = React;
const D = window.ZADM;

function PageHead({ title, sub, right }) {
  return (
    <div className="page-head">
      <div><h1>{title}</h1>{sub && <p>{sub}</p>}</div>
      {right}
    </div>
  );
}

// ================= OVERVIEW =================
function Overview({ toast }) {
  const s = D.SUMMARY;
  if (!s) return <ViewLoader text="Loading overview…" />;
  const series = (D.VOLUME_14D || []).length ? D.VOLUME_14D : [0];
  const latest = s.latest || [];
  const max = Math.max(...series, 1);
  const today = new Date().toLocaleDateString('en-NG', { weekday: 'long', month: 'long', day: 'numeric', year: 'numeric' });
  const xlab = (i) => new Date(Date.now() - (13 - i) * 86400000).toLocaleDateString('en-NG', { month: 'short', day: 'numeric' });
  return (
    <div>
      <PageHead title="Overview" sub={today + ' — live from the ledger.'} />
      <div className="kpi-grid">
        <Kpi icon="users" label="Registered users" value={(s.users || 0).toLocaleString()} delta={s.users_month + ' this month'} />
        <Kpi icon="txns" label="All-time volume" value={D.fmtM(s.volume_all)} delta={D.fmtM(s.volume_week) + ' this week'} />
        <Kpi icon="chat" label="Linked WhatsApp numbers" value={(s.wa_linked || 0).toLocaleString()} delta={s.users ? (100 * s.wa_linked / s.users).toFixed(1) + '% of users' : '—'} />
        <Kpi icon="fx" label="FX converted (30d)" value={D.fmtM(s.fx_30d)} />
      </div>
      <div className="grid-2-1">
        <Card title="Daily volume" sub="Last 14 days" right={<Badge v="success">{s.success_rate}% success</Badge>}>
          <div className="bars">
            {series.map((v, i) => (
              <div key={i} className="bar-col" title={D.fmtM(v)}>
                <div className="bar" style={{ height: (v / max) * 100 + '%', opacity: i === series.length - 1 ? 1 : 0.45 + (i / series.length) * 0.5 }}></div>
              </div>
            ))}
          </div>
          <div className="bars-x"><span>{xlab(0)}</span><span>{xlab(7)}</span><span>{xlab(13)}</span></div>
        </Card>
        <Card title="Provider health" sub="Live integrations">
          <div className="prov-list">
            {(D.PROVIDERS || []).map((p) => (
              <div key={p.name} className="prov-row">
                <div><div className="prov-name">{p.name}</div><div className="prov-role">{p.role}</div></div>
                <div style={{ textAlign: 'right' }}><Badge v={p.status} /><div className="prov-up num">{p.uptime}</div></div>
              </div>
            ))}
          </div>
        </Card>
      </div>
      <Card title="Latest transactions" sub="Across app and WhatsApp" pad={false}>
        {latest.length ? <TxnTable rows={latest} compact /> : <Empty text="No transactions yet." />}
      </Card>
    </div>
  );
}

// ================= TRANSACTIONS =================
const CHANNELS = { app: 'App', whatsapp: 'WhatsApp', reserved_account: 'Bank account', admin: 'Admin', other: 'Other' };
const TXN_FILTERS = {
  status: ['Status', { successful: 'Successful', pending: 'Pending', failed: 'Failed', under_review: 'Under review', flagged: 'Flagged' }],
  type: ['Service', { transfer: 'Transfer', fund: 'Funding', refund: 'Refund / reversal', airtime: 'Airtime', data: 'Data',
    electricity: 'Electricity', cable: 'Cable TV', fx: 'FX', exam: 'Exam PIN', betting: 'Betting', card: 'Card',
    loan: 'Loan', save: 'Savings', other: 'Other' }],
  channel: ['Channel', CHANNELS],
  direction: ['Direction', { in: 'Credit', out: 'Debit' }],
  currency: ['Currency', { ngn: 'NGN', usd: 'USD', gbp: 'GBP', cad: 'CAD', cny: 'CNY' }],
  sort: ['Order', { oldest: 'Oldest first' }],
};

function TxnTable({ rows, compact, onRow, scoped }) {
  return (
    <table className="tbl">
      <thead><tr><th>Reference</th>{!scoped && <th>User</th>}<th>Detail</th><th>Channel</th><th className="r">Amount</th><th>Status</th><th className="r">{compact ? "When" : "When · WAT"}</th></tr></thead>
      <tbody>
        {rows.map((t) => (
          <tr key={t.id} className={onRow ? 'click' : ''} onClick={() => onRow && onRow(t)}>
            <td className="mono">{onRow ? <button type="button" className="row-link" onClick={(e) => { e.stopPropagation(); onRow(t); }}>{t.id}</button> : t.id}</td>
            {!scoped && <td>{t.user}{!compact && <div className="dim sm">#{t.user_id}</div>}</td>}
            <td className="dim">{t.desc}</td>
            <td><Badge v={t.channel}>{CHANNELS[t.channel] || t.channel}</Badge></td>
            <td className={'r num ' + (t.amt > 0 ? 'pos' : '')}>{D.fmtN(t.amt, t.cur)}</td>
            <td><Badge v={t.status}>{t.status === 'under_review' ? 'under review' : t.status}</Badge></td>
            <td className="r dim num">{compact ? D.fmtT(t.time) : watTime(t.time)}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

function MoneyReviews({ toast, refresh }) {
  const [form, setForm] = useState(null);
  const [busy, setBusy] = useState(false);
  const label = (value) => String(value || '').replace(/_/g, ' ');
  const open = (kind, row) => {
    const choices = row.dispositions || (kind === 'reversal' ? D.REVERSAL_DISPOSITIONS
      : kind === 'card' ? D.CARD_FUNDING_DISPOSITIONS
      : D.FUNDING_REVIEW_DISPOSITIONS);
    const evidence = kind === 'reversal' ? row.provider_reference
      : kind === 'funding' ? (row.evidence_reference || row.provider_reference || '')
      : '';
    const amount = kind === 'reversal'
      ? ((row.observed_amounts || [])[0] || row.original_amount || '')
      : row.amount || '';
    const payoutReferences = kind === 'reversal'
      ? (row.payout_references || (row.payout_reference ? [row.payout_reference] : []))
      : [];
    setForm({
      kind, row, disposition: '', reason: '', evidence, amount,
      // Multiple durable payout associations are deliberately not defaulted:
      // the maker must choose which held payout the evidence resolves.
      payoutReference: payoutReferences.length === 1 ? payoutReferences[0] : '',
      payoutReferences,
      choices: choices || [],
    });
  };
  const update = (key, value) => setForm((old) => ({ ...old, [key]: value }));
  // Balances with no bank account: a confirmed test/staff balance is written off,
  // never real customer money (that is funded into the customer's new account).
  const [wo, setWo] = useState(null);
  const origins = (row) => Object.entries(row.origins || {}).map(([k, v]) => label(k) + ' ₦' + v).join(', ') || '—';
  const openWriteOff = (row) => setWo({ row, reason: '', confirmed: false });
  const submitWriteOff = async () => {
    if (!wo.confirmed) return toast('⚠ Confirm this is a test or staff balance, not customer money');
    if (wo.reason.trim().length < 12) return toast('⚠ Say whose account this is and who confirmed it (at least 12 characters)');
    if (wo.reason.trim().length > 160) return toast('⚠ Keep the reason to 160 characters');
    setBusy(true);
    try {
      const result = await ZAPI.unbackedWriteoff({
        user_id: wo.row.user_id, amount: wo.row.balance,
        reason: wo.reason.trim(), confirm_test_account: true,
      });
      toast('Write-off request #' + result.approval_id + ' created — a different finance operator must approve it');
      setWo(null);
      await refresh();
    } catch (e) { toast('⚠ ' + e.message); }
    setBusy(false);
  };
  const submit = async () => {
    if (!form.disposition) return toast('⚠ Choose an accounting treatment');
    if (form.kind === 'reversal' && form.payoutReferences.length > 1 && !form.payoutReference) return toast('⚠ Choose the payout this evidence resolves');
    if (form.reason.trim().length < 12) return toast('⚠ Enter a clear reason of at least 12 characters');
    if (form.evidence.trim().length < 4) return toast('⚠ Enter the provider evidence reference you checked');
    if (!form.amount || Number(form.amount) <= 0) return toast('⚠ Enter the amount confirmed by the evidence');
    const payload = {
      reference: form.kind === 'reversal' ? form.payoutReference : form.row.reference,
      evidence_reference: form.evidence.trim(),
      disposition: form.disposition,
      reason: form.reason.trim(),
      confirmed_amount: String(form.amount).trim(),
    };
    setBusy(true);
    try {
      const result = form.kind === 'reversal'
        ? await ZAPI.reversalResolution(payload)
        : form.kind === 'card'
          ? await ZAPI.cardFundingResolution(payload)
          : await ZAPI.fundingResolution(payload);
      toast('Resolution request #' + result.approval_id + ' created — a different finance operator must approve it');
      setForm(null);
      await refresh();
    } catch (e) { toast('⚠ ' + e.message); }
    setBusy(false);
  };
  const unbacked = D.UNBACKED_CASES || [];
  const empty = !D.REVERSAL_CASES.length && !D.CARD_FUNDING_CASES.length && !D.FUNDING_REVIEW_CASES.length && !unbacked.length;
  return (
    <div style={{ marginTop: 16 }}>
      <Card title="Money reviews" sub="Provider evidence is held here until one operator proposes a treatment and another approves it" pad={false}>
        {empty && <Empty text="No reversal, card-funding, wallet-funding or unbacked-balance cases need review." />}
        {!!D.REVERSAL_CASES.length && (
          <React.Fragment>
            <div className="card-sub" style={{ padding: '14px 16px 4px' }}>Bank returns / payout reversals</div>
            <table className="tbl">
              <thead><tr><th>Evidence</th><th>Payout</th><th>Customer</th><th>Observed amount(s)</th><th>State</th><th></th></tr></thead>
              <tbody>{D.REVERSAL_CASES.map((r) => (
                <tr key={'rev-' + r.id}>
                  <td className="mono">{r.provider_reference}</td>
                  <td className="mono">{(r.payout_references || (r.payout_reference ? [r.payout_reference] : [])).join(', ') || 'unmatched'}</td>
                  <td>{r.customer}</td>
                  <td className="num">{(r.observed_amounts || [r.original_amount]).join(', ')}</td>
                  <td><Badge v={r.state === 'conflict' ? 'flagged' : 'pending'}>{r.state}</Badge></td>
                  <td className="r"><button className="btn primary sm-btn" onClick={() => open('reversal', r)}>Propose resolution</button></td>
                </tr>
              ))}</tbody>
            </table>
          </React.Fragment>
        )}
        {!!D.CARD_FUNDING_CASES.length && (
          <React.Fragment>
            <div className="card-sub" style={{ padding: '14px 16px 4px' }}>Unresolved card funding</div>
            <table className="tbl">
              <thead><tr><th>Reference</th><th>Card</th><th>Customer</th><th>Amount</th><th>Review</th><th></th></tr></thead>
              <tbody>{D.CARD_FUNDING_CASES.map((r) => (
                <tr key={'card-' + r.reference}>
                  <td className="mono">{r.reference}</td>
                  <td>{r.card_last4 ? '•••• ' + r.card_last4 : '—'}</td>
                  <td>{r.customer}</td>
                  <td className="num">{D.fmtN(Number(r.amount), r.currency)}</td>
                  <td><Badge v="pending">{label(r.review_type)}</Badge></td>
                  <td className="r"><button className="btn primary sm-btn" onClick={() => open('card', r)}>Propose resolution</button></td>
                </tr>
              ))}</tbody>
            </table>
          </React.Fragment>
        )}
        {!!D.FUNDING_REVIEW_CASES.length && (
          <React.Fragment>
            <div className="card-sub" style={{ padding: '14px 16px 4px' }}>Wallet funding holds</div>
            <table className="tbl">
              <thead><tr><th>Reference</th><th>Customer</th><th>Requested</th><th>Observed</th><th>Reason</th><th></th></tr></thead>
              <tbody>{D.FUNDING_REVIEW_CASES.map((r) => (
                <tr key={'fund-' + r.reference}>
                  <td className="mono">{r.reference}</td>
                  <td>{r.customer}</td>
                  <td className="num">{D.fmtN(Number(r.amount), 'NGN')}</td>
                  <td className="num">{r.observed_amount ? r.observed_currency + ' ' + r.observed_amount : '—'}</td>
                  <td>{label(r.review_reason)}</td>
                  <td className="r"><button className="btn primary sm-btn" onClick={() => open('funding', r)}>Propose resolution</button></td>
                </tr>
              ))}</tbody>
            </table>
          </React.Fragment>
        )}
        {!!unbacked.length && (
          <React.Fragment>
            <div className="card-sub" style={{ padding: '14px 16px 4px' }}>Balances with no bank account (the settlement report's shortfall)</div>
            <table className="tbl">
              <thead><tr><th>User</th><th>Customer</th><th className="r">Balance</th><th>Built from</th><th>State</th><th></th></tr></thead>
              <tbody>{unbacked.map((r) => {
                const blocked = r.pending_approval_id ? 'Request #' + r.pending_approval_id + ' waiting'
                  : r.pending_transaction ? 'Pending transaction'
                  : !r.ledger_agrees ? 'Ledger mismatch' : '';
                return (
                  <tr key={'unbacked-' + r.user_id}>
                    <td className="mono">#{r.user_id}</td>
                    <td>{r.customer}</td>
                    <td className="r num">{D.fmtN(Number(r.balance), 'NGN')}</td>
                    <td className="sm">{origins(r)}</td>
                    <td>{blocked ? <Badge v="pending">{blocked}</Badge> : <Badge v="flagged">no bank account</Badge>}</td>
                    <td className="r"><button className="btn primary sm-btn" disabled={!!blocked} onClick={() => openWriteOff(r)}>Propose write-off</button></td>
                  </tr>
                );
              })}</tbody>
            </table>
          </React.Fragment>
        )}
      </Card>
      <Drawer open={!!wo} onClose={() => !busy && setWo(null)} title="Write off a test or staff balance">
        {wo && (
          <div>
            <div className="note warn"><Icon name="alert" size={15} /> Only for a test or staff account. Real customer money is owed to the customer and must be funded into their new account instead. Nothing moves until a different finance operator approves.</div>
            <div className="kv"><span>User</span><b className="mono">#{wo.row.user_id} · {wo.row.customer}</b></div>
            <div className="kv"><span>Balance to write off</span><b className="num">{D.fmtN(Number(wo.row.balance), 'NGN')}</b></div>
            <div className="kv"><span>Built from</span><b>{origins(wo.row)}</b></div>
            <p className="sm dim">{wo.row.next_step}</p>
            <label className="sm" style={{ display: 'flex', gap: 8, alignItems: 'flex-start', margin: '12px 0' }}>
              <input type="checkbox" checked={wo.confirmed} onChange={(e) => setWo((old) => ({ ...old, confirmed: e.target.checked }))} />
              <span>I have confirmed this is a test or staff account and nobody is owed this money.</span>
            </label>
            <label className="f-label">Reason</label>
            <textarea className="f-input" rows="3" maxLength={160} value={wo.reason} onChange={(e) => setWo((old) => ({ ...old, reason: e.target.value }))} placeholder="Whose account this is and who confirmed it, e.g. staff test account, confirmed by Ade" />
            <div className="drawer-actions">
              <button className="btn ghost" disabled={busy} onClick={() => setWo(null)}>Cancel</button>
              <button className="btn primary" disabled={busy || !wo.confirmed} onClick={submitWriteOff}>{busy ? 'Submitting…' : 'Send for second approval'}</button>
            </div>
          </div>
        )}
      </Drawer>
      <Drawer open={!!form} onClose={() => !busy && setForm(null)} title="Propose money-review resolution">
        {form && (
          <div>
            <div className="note warn"><Icon name="alert" size={15} /> This does not move money now. A different finance operator must approve the exact evidence and treatment.</div>
            {form.kind === 'reversal' && form.payoutReferences.length > 1 ? (
              <React.Fragment>
                <label className="f-label">Payout to resolve</label>
                <select className="f-input" value={form.payoutReference} onChange={(e) => update('payoutReference', e.target.value)}>
                  <option value="">Choose payout…</option>
                  {form.payoutReferences.map((reference) => <option key={reference} value={reference}>{reference}</option>)}
                </select>
              </React.Fragment>
            ) : (
              <div className="kv"><span>Reference</span><b className="mono">{form.kind === 'reversal' ? (form.payoutReference || 'unmatched') : form.row.reference}</b></div>
            )}
            {form.kind === 'reversal' ? (
              // For a returned credit this value is how the server finds the
              // evidence row, so it is fixed; notes belong in Reason.
              <div className="kv"><span>Bank evidence</span><b className="mono">{form.evidence || '—'}</b></div>
            ) : (
              <React.Fragment>
                <label className="f-label">Provider evidence reference</label>
                <input className="f-input" value={form.evidence} onChange={(e) => update('evidence', e.target.value)} placeholder="Statement, trace or settlement reference" />
              </React.Fragment>
            )}
            <label className="f-label">Confirmed amount</label>
            {form.kind === 'reversal' && (form.row.observed_amounts || []).length > 1
              ? <select className="f-input" value={form.amount} onChange={(e) => update('amount', e.target.value)}>
                  {(form.row.observed_amounts || []).map((amount) => <option key={amount} value={amount}>{amount}</option>)}
                </select>
              : <input className="f-input" type="number" min="0.01" step="0.01" value={form.amount} onChange={(e) => update('amount', e.target.value)} />}
            <label className="f-label">Accounting treatment</label>
            <select className="f-input" value={form.disposition} onChange={(e) => update('disposition', e.target.value)}>
              <option value="">Choose treatment…</option>
              {form.choices.map((choice) => <option key={choice} value={choice}>{label(choice)}</option>)}
            </select>
            <label className="f-label">Reason</label>
            <textarea className="f-input" rows="4" value={form.reason} onChange={(e) => update('reason', e.target.value)} placeholder="What evidence was checked and why this treatment is correct" />
            <div className="drawer-actions">
              <button className="btn ghost" disabled={busy} onClick={() => setForm(null)}>Cancel</button>
              <button className="btn primary" disabled={busy} onClick={submit}>{busy ? 'Submitting…' : 'Send for second approval'}</button>
            </div>
          </div>
        )}
      </Drawer>
    </div>
  );
}

function Ledger({ toast, revision, customer }) {
  const { can } = useRole();
  const list = usePortalList('transactions', revision, customer ? customer.id : undefined);
  const [sel, setSel] = useState(null);
  const [rechecking, setRechecking] = useState(false);
  const requery = async () => {
    if (!sel || rechecking || !can.money || !sel.canRequery) return;
    const confirmed = await confirmAction({ title: 'Requery this payment?', confirmLabel: 'Requery provider',
      body: sel.id + ' · ' + sel.user + '. The provider response may settle or refund this payment.' });
    if (!confirmed) return;
    setRechecking(true);
    try {
      const r = await ZAPI.txnRequery(sel.id);
      toast(sel.id + ' requeried — now ' + r.status + ' (audit logged)');
      setSel(null);
      list.reload();
    } catch (e) { toast('⚠ ' + e.message); }
    finally { setRechecking(false); }
  };
  return <div className="ledger">
    <ListFilters list={list} choices={TXN_FILTERS} amounts
      search={customer ? 'Search reference or description…' : 'Reference, service, name, phone, email or #ID…'} />
    <ListPager list={list} />
    <Card pad={false} style={{ overflowX: 'auto' }}>
      {list.rows.length ? <TxnTable rows={list.rows} scoped={!!customer} onRow={setSel} /> :
        !list.busy && !list.error && <Empty text="No transactions match these filters." />}
    </Card>
    <ListPager list={list} bottom />
      <Drawer open={!!sel} onClose={() => setSel(null)} title={sel ? sel.id : ''}>
        {sel && (
          <div>
            <div className="kv"><span>User</span><b>{sel.user} · #{sel.user_id}</b></div>
            <div className="kv"><span>When · WAT</span><b>{watTime(sel.time)}</b></div>
            <div className="kv"><span>Direction</span><b>{sel.direction === 'in' ? 'Credit' : 'Debit'}</b></div>
            <div className="kv"><span>Detail</span><b>{sel.desc}</b></div>
            <div className="kv"><span>Amount</span><b className="num">{D.fmtN(sel.amt, sel.cur)}</b></div>
            <div className="kv"><span>Channel</span><Badge v={sel.channel}>{CHANNELS[sel.channel] || sel.channel}</Badge></div>
            <div className="kv"><span>Status</span><Badge v={sel.status}>{sel.status === 'under_review' ? 'under review' : sel.status}</Badge></div>
            {sel.underReview
              ? <div className="note warn"><Icon name="alert" size={15} /> Conflicting provider evidence is under finance review. Do not mark this settled or ask the customer to retry.</div>
              : sel.status === 'flagged'
              ? <div className="note warn">Flagged for review. Check the settlement record before taking action.</div>
              : sel.canRequery
              ? <div className="note warn"><Icon name="alert" size={15} /> Provider timeout — money held PENDING. Requery settles it (success) or refunds it (definitive failure), exactly like the reconcile cron.</div>
              : sel.status === 'success' || sel.status === 'successful'
              ? <div className="note"><Icon name="check" size={15} /> Settled. Failed payouts auto-refund via the reversal webhook; purchases via reconciliation.</div>
              : sel.status === 'failed'
              ? <div className="note warn"><Icon name="alert" size={15} /> Failed. Check the customer's history for the matching refund before telling them anything.</div>
              : <div className="note warn"><Icon name="alert" size={15} /> Not settled yet. The provider or bank has not confirmed it; reconciliation settles or refunds it.</div>}
            <div className="drawer-actions">
              <button className="btn primary" disabled={rechecking || !can.money || !sel.canRequery} onClick={requery}>{rechecking ? 'Checking…' : 'Requery provider'}</button>
            </div>
            {!can.money && <p className="rbac-note"><Icon name="lock" size={13} /> Your role can't perform money actions.</p>}
          </div>
        )}
      </Drawer>
  </div>;
}

function Transactions({ toast, refresh, revision }) {
  const { can } = useRole();
  const [approvalBusy, setApprovalBusy] = useState(false);
  const moneyApprovals = (D.APPROVALS || [])
    .filter((r) => r.action !== 'whatsapp.broadcast');
  const decideApproval = async (row, approve) => {
    const ok = await confirmAction(approve
      ? { title: 'Approve request #' + row.id + '?', body: 'This executes the held money action (' + row.action + ') now. It cannot be undone from the console.', confirmLabel: 'Approve and execute' }
      : { title: 'Reject request #' + row.id + '?', body: 'The request is closed and nothing is executed.', confirmLabel: 'Reject', danger: true });
    if (!ok) return;
    setApprovalBusy(true);
    try {
      const result = await ZAPI.approvalDecide(
        row.id, approve,
        approve ? 'Finance evidence checked' : 'Finance request rejected'
      );
      if (!approve) {
        toast('Request #' + row.id + ' rejected');
      } else if (result.status === 'executed') {
        toast('Request #' + row.id + ' approved and executed');
      } else {
        const error = result.result && result.result.error ? ': ' + result.result.error : '';
        toast('⚠ Request #' + row.id + ' was not executed (' + result.status + ')' + error);
      }
      await refresh();
    } catch (e) { toast('⚠ ' + e.message); }
    setApprovalBusy(false);
  };
  return (
    <div>
      <PageHead title="Transactions" sub="Use positive amounts for both credits and debits." />
      <Ledger toast={toast} revision={revision} />
      {can.money && <MoneyReviews toast={toast} refresh={refresh} />}
      {can.money && <div style={{ marginTop: 16 }}>
        <Card title="Pending finance approvals" sub="A different finance operator must decide each held money action" pad={false}>
          {moneyApprovals.length ? (
            <table className="tbl">
              <thead><tr><th>Request</th><th>Action</th><th>Reference / treatment</th><th>Requested by</th><th></th></tr></thead>
              <tbody>{moneyApprovals.map((r) => (
                <tr key={r.id}>
                  <td className="mono">#{r.id}</td>
                  <td className="mono">{r.action}</td>
                  <td>
                    <b className="mono">{(r.payload || {}).reference || (r.payload || {}).evidence_reference || ((r.payload || {}).uid || (r.payload || {}).user_id ? 'user #' + ((r.payload || {}).uid || (r.payload || {}).user_id) : '—')}</b>
                    {(r.payload || {}).evidence_reference && (r.payload || {}).reference
                      ? <div className="sm dim">Evidence: {(r.payload || {}).evidence_reference}</div> : null}
                    <div className="sm dim">{r.action === 'wallet.unbacked_balance_writeoff'
                      ? 'write off test balance (debit to zero)'
                      : ((r.payload || {}).disposition || 'manual credit')}</div>
                    {r.action === 'wallet.unbacked_balance_writeoff' && (r.payload || {}).origins
                      ? <div className="sm dim">Built from: {Object.entries((r.payload || {}).origins).map(([k, v]) => k.replace(/_/g, ' ') + ' ₦' + v).join(', ')}</div> : null}
                    {((r.payload || {}).confirmed_amount || (r.payload || {}).amount)
                      ? <div className="sm num">Amount: ₦{(r.payload || {}).confirmed_amount || (r.payload || {}).amount}</div> : null}
                    <div className="sm dim">{r.reason || (r.payload || {}).reason || (r.payload || {}).operator_reference || ''}</div>
                  </td>
                  <td>{r.requested_by}{r.is_own_request ? ' (you)' : ''}</td>
                  <td className="r">
                    <button className="btn ghost sm-btn" disabled={approvalBusy || !r.can_decide}
                      onClick={() => decideApproval(r, false)}>Reject</button>{' '}
                    <button className="btn primary sm-btn" disabled={approvalBusy || !r.can_decide}
                      onClick={() => decideApproval(r, true)}>Approve</button>
                  </td>
                </tr>
              ))}</tbody>
            </table>
          ) : <Empty text="No finance requests are waiting for your role." />}
        </Card>
      </div>}
    </div>
  );
}

// ================= USERS & KYC =================
function Users({ toast, revision, initial }) {
  const { can } = useRole();
  const list = usePortalList('users', revision, undefined, undefined, initial);
  const { rows } = list;
  const [sel, setSel] = useState(null);
  const [history, setHistory] = useState(false);
  const close = () => { setHistory(false); setSel(null); };
  // The strongest check passed, and the tier the server computed. The tier is
  // not a function of the check (BVN or NIN gives Tier 1; face gives Tier 2), so
  // it comes from the row rather than from this label.
  const STEP_BADGE = { verified: 'success', waiting: 'pending', no_answer: 'pending', filled: 'sending', rejected: 'failed', none: 'none' };
  const CHECK_LABEL = { face: 'Face verified', nin: 'NIN verified', bvn: 'BVN verified', pending: 'Pending' };
  const KYC_LABEL = (u) => (u.kyc === 'pending' ? 'Pending' : 'Tier ' + u.tier + ' · ' + (CHECK_LABEL[u.kyc] || u.kyc));
  const CONFIRM = {
    freeze: { title: 'Freeze this account?', body: 'The customer is signed out everywhere and cannot move money until someone unfreezes the account.', confirmLabel: 'Freeze account', danger: true },
    unfreeze: { title: 'Unfreeze this account?', body: 'The customer can sign in and move money again.', confirmLabel: 'Unfreeze' },
    tier2_retry: { title: 'Ask to retry Tier 2?', body: 'Sends a WhatsApp message saying Tier 2 verification failed, with a new face check link that works for 15 minutes. Best sent while the customer has their phone, BVN and NIN ready.', confirmLabel: 'Send message' },
    ai_on: { title: 'Turn smart replies on?', body: 'Free-form messages from this customer will be read by the AI model. Only do this if the customer asked for it.', confirmLabel: 'Turn AI on' },
  };
  const act = async (action, label) => {
    if (CONFIRM[action] && !(await confirmAction({ ...CONFIRM[action], title: CONFIRM[action].title.replace('this account', sel.name + "'s account") }))) return;
    try {
      const done = await ZAPI.userAction(sel.id, action);
      toast(done && done.message ? done.message + ' (audit logged)' : sel.name + ' ' + label + ' (audit logged)');
      close(); list.reload();
    } catch (e) { toast('⚠ ' + e.message); }
  };
  return (
    <div>
      <PageHead title="Users & KYC" />
      <ListFilters list={list} search="Name, phone, email or #ID…" dates="Joined" choices={{
        status: ['Account', { active: 'Active', frozen: 'Frozen' }],
        tier: ['Tier', { 1: 'Tier 1', 2: 'Tier 2', 3: 'Tier 3' }],
        kyc: ['Strongest check', CHECK_LABEL],
        link: ['WhatsApp', { linked: 'Linked', unlinked: 'Unlinked' }],
      }} />
      <ListPager list={list} />
      <div className="card user-directory">
        {rows.length ? (
          <table className="tbl user-table" aria-label="Users and verification">
            <thead><tr>
              <th scope="col">User</th><th scope="col" className="contact">Contact</th>
              <th scope="col">KYC</th><th scope="col" className="link-state">WhatsApp</th>
              <th scope="col" className="r balance">NGN balance</th><th scope="col" className="account-state">Status</th>
            </tr></thead>
            <tbody>
              {rows.map((u) => (
                <tr key={u.id} className="click" onClick={() => setSel(u)}>
                  <td className="identity">
                    <div className="u-cell">
                      <span className="avatar" aria-hidden="true">{initials(u.name)}</span>
                      <div>
                        <button type="button" className="row-link" onClick={(e) => { e.stopPropagation(); setSel(u); }}>{u.name}</button>
                        <div className="dim sm">#{u.id} · joined {u.joined}</div>
                      </div>
                    </div>
                  </td>
                  <td className="contact dim">{u.phone}<div className="sm">{u.email}</div></td>
                  <td className="verification">
                    <span className="compact-label" aria-hidden="true">KYC</span>
                    <Badge v={u.kyc}>{KYC_LABEL(u)}</Badge>
                    {u.kycNote && <div className="dim sm" style={{ marginTop: 4 }}>{u.kycNote}</div>}
                  </td>
                  <td className="link-state">
                    <span className="compact-label" aria-hidden="true">WhatsApp</span>
                    <Badge v={u.wa === 'active' ? 'whatsapp' : u.wa}>{u.wa === 'active' ? 'Linked' : 'Unlinked'}</Badge>
                  </td>
                  <td className="balance r num">
                    <span className="compact-label" aria-hidden="true">NGN balance</span>
                    {D.fmtN((u.wallets || {}).NGN || 0, 'NGN')}
                  </td>
                  <td className="account-state">
                    <span className="compact-label" aria-hidden="true">Account</span>
                    <Badge v={u.status} />
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        ) : !list.busy && !list.error && <Empty text="No users match these filters." />}
      </div>
      <ListPager list={list} bottom />
      <Drawer key={history ? 'history' : 'profile'} open={!!sel} onClose={close}
        width={history ? 1180 : 460} title={sel ? (history ? 'Transaction history · ' : '') + sel.name + ' · #' + sel.id : ''}>
        {sel && history && <React.Fragment>
          <div className="history-nav">
            <button className="btn ghost sm-btn" onClick={() => setHistory(false)}>← Back to customer</button>
            <span className="sm">Only this customer’s transactions</span>
          </div>
          <Ledger key={sel.id} customer={sel} toast={toast} revision={revision} />
        </React.Fragment>}
        {sel && !history && (
          <div>
            <button type="button" className="btn primary w100 history-open" onClick={() => setHistory(true)}>
              <Icon name="txns" size={17} /> View all transactions <Icon name="arrow" size={16} />
            </button>
            <div className="kv"><span>Strongest check</span><Badge v={sel.kyc}>{CHECK_LABEL[sel.kyc] || sel.kyc}</Badge></div>
            <div className="kv"><span>Tier</span><b>Tier {sel.tier}</b></div>
            {sel.kycNote ? <div className="kv"><span>Next tier</span><b>{sel.kycNote}</b></div> : null}
            {(sel.kycSteps || []).length > 0 && <h4 className="drawer-sec">KYC submitted</h4>}
            {(sel.kycSteps || []).map((s) => (
              <div className="kv" key={s.step}>
                <span>{s.step}</span>
                <span style={{ textAlign: 'right' }}>
                  <Badge v={STEP_BADGE[s.state] || 'none'}>{s.label}</Badge>
                  {s.at ? <div className="dim sm" style={{ marginTop: 3 }}>{new Date(s.at).toLocaleString('en-NG', { timeZone: 'Africa/Lagos', day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' })}</div> : null}
                </span>
              </div>
            ))}
            {(sel.kycSteps || []).length > 0 && <h4 className="drawer-sec">Account</h4>}
            <div className="kv"><span>Account status</span><Badge v={sel.status} /></div>
            <div className="kv"><span>WhatsApp</span><b>{sel.wa === 'active' ? 'Linked · AI ' + (sel.aiEnabled ? 'on' : 'off') : sel.wa}</b></div>
            <div className="kv"><span>Marketing opt-in</span><b>{sel.marketingOptIn ? 'Yes' : 'No'}</b></div>
            <h4 className="drawer-sec">Currency wallets</h4>
            <div className="wallets">
              {Object.entries(sel.wallets || {}).map(([c, v]) => (
                <div key={c} className={'wallet' + (v > 0 ? '' : ' zero')}><span>{c}</span><b className="num">{D.fmtN(v, c)}</b></div>
              ))}
            </div>
            <div className="drawer-actions">
              <button className="btn ghost" disabled={!can.users} onClick={() => act('unlock_pin', 'PIN unlocked')}>Unlock PIN</button>
              {/* The customer normally grants this themselves by replying "ai on".
                  Support needs it too, for anyone who asks on a call — and the
                  panel showed the state with no way to act on it, which reads as
                  a broken integration rather than a consent that is simply off. */}
              {sel.wa === 'active' && (sel.aiEnabled
                ? <button className="btn ghost" disabled={!can.users}
                          onClick={() => act('ai_off', 'smart replies off')}>Turn AI off</button>
                : <button className="btn ghost" disabled={!can.users}
                          onClick={() => act('ai_on', 'smart replies on')}>Turn AI on</button>)}
              {sel.wa === 'active' && sel.status !== 'frozen' && sel.tier === 1 && sel.kyc !== 'face' && sel.kyc !== 'pending' &&
                <button className="btn ghost" disabled={!can.users}
                        onClick={() => act('tier2_retry', 'asked to retry Tier 2')}>Ask to retry Tier 2</button>}
              {sel.status === 'frozen'
                ? <button className="btn primary" disabled={!can.users} onClick={() => act('unfreeze', 'unfrozen')}>Unfreeze account</button>
                : <button className="btn danger" disabled={!can.users} onClick={() => act('freeze', 'frozen — sessions revoked')}>Freeze account</button>}
            </div>
            {!can.users && <p className="rbac-note"><Icon name="lock" size={13} /> Your role can't modify users.</p>}
          </div>
        )}
      </Drawer>
    </div>
  );
}

// ================= FX & TREASURY =================
function Fx({ toast, refresh }) {
  const { can } = useRole();
  const [margin, setMargin] = useState(D.FX.margin);
  const applyMargin = async () => {
    if (!(await confirmAction({ title: 'Set the FX margin to ' + margin + ' bps?', body: 'Every new customer quote uses this margin immediately (currently ' + D.FX.margin + ' bps).', confirmLabel: 'Apply margin' }))) return;
    try { await ZAPI.fxMargin(margin); toast('fx_margin_bps set to ' + margin + ' (audit logged)'); refresh(); }
    catch (e) { toast('⚠ ' + e.message); }
  };
  const setCorridor = async (pair, v) => {
    if (!v && !(await confirmAction({ title: 'Pause ' + pair + ' settlement?', body: 'Customers can still see quotes but conversions in this corridor will be refused until it is enabled again.', confirmLabel: 'Pause corridor', danger: true }))) return;
    try { await ZAPI.fxCorridor(pair.split('/')[1], v); toast(pair + ' settlement ' + (v ? 'enabled' : 'paused') + ' (audit logged)'); refresh(); }
    catch (e) { toast('⚠ ' + e.message); }
  };
  const FLAGS = { 'NGN/USD': '🇺🇸', 'NGN/GBP': '🇬🇧', 'NGN/CAD': '🇨🇦', 'NGN/CNY': '🇨🇳' };
  return (
    <div>
      <PageHead title="FX & Treasury" sub="Rates from Fincra · customer rate = provider rate + margin" />
      <div className="grid-2-1">
        <Card title="Corridors & live rates" sub={'Customer margin: ' + D.FX.margin + ' bps'} pad={false}>
          <table className="tbl">
            <thead><tr><th>Corridor</th><th className="r">Provider rate</th><th className="r">Customer rate</th><th className="r">24h volume</th><th>Settle</th></tr></thead>
            <tbody>
              {D.FX.rates.map((r) => (
                <tr key={r.pair}>
                  <td><b style={{ whiteSpace: 'nowrap' }}>{FLAGS[r.pair] || ''} {r.pair}</b>{r.pair === 'NGN/CNY' && <div className="sm dim">Quotes only</div>}</td>
                  <td className="r num">{r.provider ? '₦' + r.provider.toLocaleString('en-NG', { minimumFractionDigits: 2 }) : '—'}</td>
                  <td className="r num"><b>{r.customer ? '₦' + r.customer.toLocaleString('en-NG', { minimumFractionDigits: 2 }) : '—'}</b></td>
                  <td className="r num">{r.vol24 ? D.fmtN(r.vol24, 'NGN') : '—'}</td>
                  <td>
                    <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                      <Toggle on={r.settle} disabled={!can.money || r.pair === 'NGN/CNY'} label={r.pair}
                        onChange={(v) => setCorridor(r.pair, v)} />
                    </div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </Card>
        <div style={{ display: 'grid', gap: 16, alignContent: 'start' }}>
          <Card title="FX margin" sub="fx_margin_bps — applied to every quote">
            <div className="margin-edit">
              <input type="range" min="0" max="1000" step="5" value={margin} disabled={!can.money} onChange={(e) => setMargin(+e.target.value)} />
              <div className="margin-val num">{margin} <span>bps</span></div>
            </div>
            <button className="btn primary w100" disabled={!can.money || margin === D.FX.margin} onClick={applyMargin}>Apply margin</button>
            {!can.money && <p className="rbac-note"><Icon name="lock" size={13} /> Finance or super admin only.</p>}
          </Card>
          <Card title="Customer balances" sub="Total user funds by currency (treasury liabilities)">
            {D.FX.float.map((f) => (
              <div key={f.cur} className="kv tight"><span>{f.cur} <em className="dim">· {f.provider}</em></span><b className="num">{D.fmtN(f.bal, f.cur)}</b></div>
            ))}
            {D.FX.ngn_test_balance > 0 && (
              <p className="dim sm" style={{ marginTop: 8 }}>
                Excludes {D.fmtN(D.FX.ngn_test_balance, 'NGN')} of test funds in {D.FX.ngn_test_wallets} test wallet{D.FX.ngn_test_wallets === 1 ? '' : 's'}.
              </p>
            )}
          </Card>
        </div>
      </div>
      <Card title="Quote safety rules" sub="Enforced by the settlement service — not editable here">
        <div className="rules">
          <div className="rule"><Icon name="check" size={15} /> Quotes are single-use and expiry-checked — a stale rate is never settled.</div>
          <div className="rule"><Icon name="check" size={15} /> Settlement is atomic: debit source, credit target, ledger pair tagged with currency.</div>
          <div className="rule"><Icon name="check" size={15} /> CNY is corridor-blocked from settlement until a partner is live (quotes only).</div>
        </div>
      </Card>
    </div>
  );
}

Object.assign(window, { PageHead, Overview, Transactions, TxnTable, Users, Fx });

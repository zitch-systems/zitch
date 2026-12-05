# WhatsApp journey implementation review — 5 December 2026

Compared `whatsapp-journeys.html`, main at `20ada232`, the backend handlers and
Meta's published Flow `4121362508168621` (Release 6). Meta reported 49 screens,
15 routing roots, no dangling routes and no unreachable screens. This confirms
publication, not that every runtime switch is enabled or every bank request succeeds.

| Journey | Implementation | Verification |
| --- | --- | --- |
| Sign-up | Privacy → details → SMS/password → identity link → BVN → NIN/face → address → PIN | Sign-up and Release 2–6 regression suites |
| Existing account | SMS/email code and PIN on sign-in form | Release 6 sign-in regressions |
| Menu | Menu card before numbered text; form choices route to chained screens | Menu and routing-contract tests |
| Transfer | Typed details remain in chat; menu form checks bank/name then PIN | Release 3 and form contracts |
| Airtime/data | Network detection, editable selection, current plans, confirmation and PIN | Release 3, VTU and contract tests |
| Electricity/cable | Shared verification/payment handlers, secure confirmation, receipts | Release 2/4/5; all 12 electricity choices now reachable |
| Tier upgrades | Existing verification and address flows | Already implemented; external bank/liveness outcomes need device UAT |
| Receipts/outcomes | Shared result screen, chat receipt and balance | Release suites; pending remains pending until provider confirms |

## Corrections in this change

- Add Aba, Benin and Yola to the shared provider mapping. VTpass already supported
  their service IDs, but neither the chat list nor the secure dropdown exposed them.
- Add APLE/ABEDC, BEDC and YEDC aliases and descriptions for named chat requests.
- Split lists into groups of at most ten options so Meta's row cap cannot silently
  discard providers or plans. Original option IDs remain unchanged.
- Use 16px identity-page inputs to prevent iPhone focus zoom; show focus rings;
  stack address selectors on narrow screens and wrap the code controls/header.

Native WhatsApp form styling is controlled by WhatsApp. Its published screen
contract has not changed, so these corrections do not require a Flow republish.
The backend and worker must both deploy this revision. No real customer payment,
bank identity check or phone-camera session was initiated during this review.

The HTML page retains its design examples and archived sign-up path. Its badges
are design history, not a live deployment monitor. Feature switches and external
bank responses must be checked separately before declaring a journey live.

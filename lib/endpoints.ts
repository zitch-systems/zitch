// Single source of truth for backend endpoint paths.
//
// Screens used to hardcode '/api/...' strings inline, which scattered the API
// surface and let inconsistencies creep in (e.g. both `/api/transfer/send/` and
// `/api/transfers/send/` existed in the codebase). Centralizing them here makes
// the surface auditable and refactors safe. Add new endpoints to this map and
// reference EP.<domain>.<name> from a service in lib/services/*.
//
// NOTE: paths below mirror what the screens currently call. The transfers
// duplication (`transfer` vs `transfers`) is preserved as-used and flagged for a
// backend/client reconciliation — do not "fix" a path here without confirming
// which one the live API actually serves.

export const EP = {
  auth: {
    setPassword: '/api/set-password/',
    setTransactionPin: '/api/set-transaction-pin/',
    // Forgot-PIN step 1: SMS a reset code to the verified phone.
    pinResetStart: '/api/pin/reset/start/',
    logout: '/api/logout/',
    updateInfo: '/api/update_info/',
    avatar: '/api/profile/avatar/',
    emailVerifyStart: '/api/email/verify/start/',
    emailVerifyConfirm: '/api/email/verify/confirm/',
  },
  wallet: {
    balance: '/api/wallet_balance/',
    history: '/api/user-transaction-history/',
    transactionStatus: '/api/transaction/status/',
    account: '/api/wallet/account/',
    createAccount: '/api/wallet/account/create/',
    wemaVerifyOtp: '/api/wallet/wema/verify-otp/',
    wemaResendOtp: '/api/wallet/wema/resend-otp/',
    // Combined existing-account upgrade. Once the bank has opened the NUBAN it
    // will not take a second identity on its own, so BVN + NIN + a live selfie
    // go up together. This is the ONLY route to Tier 2 for such an account —
    // without it the app's NIN screen dead-ends on the same refusal WhatsApp
    // was hitting.
    wemaUpgradeTier2: '/api/wallet/wema/upgrade-tier2/',
    // Tier 2 live face check: straight photos + head-turn frames, checked
    // before the upgrade; returns the chosen photo's proof. Nothing goes to the bank.
    wemaTier2FaceCheck: '/api/wallet/wema/tier2-face-check/',
  },
  kyc: {
    status: '/api/kyc/status/',
    bvnStart: '/api/kyc/bvn/start/',
    bvnConfirm: '/api/kyc/bvn/confirm/',
    nin: '/api/kyc/nin/',
    ninConfirm: '/api/kyc/nin/confirm/',
    address: '/api/kyc/address/',
    addressSave: '/api/kyc/address/save/',
    identityFaceStart: '/api/kyc/face/start/',
    identityFaceStatus: '/api/kyc/face/status/',
    // Verify Tier 2/3 on Account limits: applies, reports or asks again (reads the bank only).
    claim: '/api/kyc/claim/',
    // The address as its own Tier 3 request to the bank (sign-up, or after the bank refused it).
    tier3Send: '/api/kyc/tier3/send/',
  },
  transfers: {
    // Canonical (plural) paths.
    resolve: '/api/transfers/resolve/',
    send: '/api/transfers/send/',
    // The bank's fee on a transfer, debited with it (backend wallet/transfer_fees.py).
    charge: '/api/transfers/charge/',
    beneficiaries: '/api/transfers/beneficiaries/',
    // Legacy singular aliases still referenced by some screens — see NOTE above.
    resolveLegacy: '/api/transfer/resolve/',
    sendLegacy: '/api/transfer/send/',
  },
  utility: {
    buyAirtime: '/api/utility/buyairtime/',
    buyData: '/api/utility/buydata/',
    buyCable: '/api/utility/buycable/',
    buyElectricity: '/api/utility/buyelectricity/',
    validateIuc: '/api/utility/validate_iuc/',
    validateMeter: '/api/utility/validate_meter/',
    // What this customer has paid for before: numbers, meters, smartcards,
    // betting IDs (backend utility/views.py bill_recents).
    recents: '/api/utility/recents/',
  },
  cards: {
    list: '/api/cards/list/',
    create: '/api/cards/create/',
    details: '/api/cards/details/',
    fund: '/api/cards/fund/',
    freeze: '/api/cards/freeze/',
    // this card's own activity (its loads), newest first (17 Nov 2026)
    transactions: '/api/cards/transactions/',
  },
  savings: {
    rates: '/api/savings/rates/',
    list: '/api/savings/list/',
    create: '/api/savings/create/',
  },
  loans: {
    status: '/api/loans/status/',
    request: '/api/loans/request/',
    repay: '/api/loans/repay/',
  },
  betting: { fund: '/api/betting/fund/', verify: '/api/betting/verify/' },
  exams: { buy: '/api/exams/buy/', verify: '/api/exams/verify/' },
  convert: { fx: '/api/convert/fx/' },
} as const;

export type EndpointDomain = keyof typeof EP;

// KYC service — typed wrappers over the /api/kyc/* endpoints.
import { apiJson } from '@/lib/api';
import { EP } from '@/lib/endpoints';
import { walletService } from '@/lib/services/wallet';
import type { ApiResult } from '@/lib/services/types';

export type KycStatus = ApiResult<{
  tier: number;
  transaction_limit: string;
  bvn_verified: boolean;
  nin_verified: boolean;
  face_verified: boolean;
  pending?: boolean;
  identity_review_required?: boolean;
  otp_required?: boolean;
  tracking_id?: string;
  identity_verification_provider?: 'prembly' | 'wema';
  account_provider?: string;
  legacy_funding_review?: boolean;
  delivery?: string;
  delivery_channels?: ('sms' | 'email')[];
  delivery_partial?: boolean;
  delivery_notice?: string;
  otp_destination?: string;
  otp_destination_kind?: string;
  using_bvn?: boolean;
  account_setup_state?: 'ready' | 'otp_pending' | 'processing' | 'identity_verified' | 'identity_required' | 'recovery_ready' | 'legacy_funding_review' | 'bank_history_review';
  upgrade_required?: boolean;
  next_step?: string;
  /** The address as the customer gave it. */
  address?: string;
  address_verified?: boolean;
  address_verification_pending?: boolean;
  address_verification_state?: 'pending' | 'verified' | 'not_verified';
  address_verification_required?: boolean;
  email?: string;
  email_verified?: boolean;
  phone_verified?: boolean;
  identity_face_available?: boolean;
  identity_upgrade_required?: boolean;
  bank_upgrade_required?: boolean;
  bank_tier?: number;
  bank_tier_limits?: { single_inflow: string | null; daily_spend: string | null; max_balance: string | null };
  tier_name?: string;
  daily_transfer_limit?: string;
  daily_bill_limit?: string;
  id_document_verified?: boolean;
  face_rail?: 'document' | 'wema';
  tier2_face_rail?: 'prembly' | 'wema';
  tier2_face_flow?: 'prembly_sdk' | 'wema_selfie';
  tier2_face_pending?: boolean;
  tier2_requires_nin?: boolean;
  tier2_face_available?: boolean;
  tier2_unavailable_reason?: string;
  tier3_address_available?: boolean;
  tier3_address_unavailable_reason?: string;
  address_rail?: 'document' | 'wema' | 'none';
  /** Verify Tier 2: done, ready (applies on tap), processing (with the bank), not_confirmed (enter again). */
  tier2_state?: 'done' | 'ready' | 'processing' | 'not_confirmed';
  /** The bank's answer to the Tier 2 details sent at sign-up, while not confirmed. */
  tier2_review?: '' | 'pending' | 'rejected';
  tier3_review?: '' | 'rejected';
  /** Tiers whose details the bank refused: the "Details need review" pop-up. */
  details_review?: { tier: 2 | 3; at: string }[];
  /** Verify Tier 3: done, processing (with the bank), not_confirmed (enter the address again), not_sent. */
  tier3_state?: 'done' | 'ready' | 'processing' | 'not_confirmed' | 'not_sent';
}>;

export type TierClaim = KycStatus & { state?: 'upgraded' | 'processing' | 'needs_review' | 'not_confirmed' | 'needs_tier1' | 'needs_tier2' | 'unavailable' };

export type ResidentialAddress = {
  buildingNumber: string;
  apartment: string;
  street: string;
  city: string;
  town: string;
  state: string;
  lga: string;
  lcda: string;
  landmark: string;
  additionalInformation: string;
  country: string;
  fullAddress: string;
  postalCode: string;
};

export type KycVerificationFlag = 'bvn_verified' | 'nin_verified' | 'face_verified' | 'address_verified';
export type KycResponseKind = 'pending' | 'review' | 'unverified' | 'success' | 'error';
export type IdentityOtpKind = 'bvn' | 'nin';

export const isAccountOtpPending = (response: Pick<KycStatus, 'status' | 'account_setup_state'>): boolean =>
  typeof response.status === 'string'
    ? response.status === 'account_otp_pending'
    : response.account_setup_state === 'otp_pending';

export const identityOtpKind = (
  response: Pick<KycStatus, 'using_bvn' | 'otp_destination_kind'>,
  fallbackKind: IdentityOtpKind,
): IdentityOtpKind => response.using_bvn === true || response.otp_destination_kind === 'bvn'
  ? 'bvn'
  : response.using_bvn === false || response.otp_destination_kind === 'nin'
    ? 'nin'
    : fallbackKind;

/**
 * Resolve the bank OTP continuation returned by face-start. The tracking
 * reference belongs to the identity named by the server, so it takes
 * precedence over the screen that initiated the face request.
 */
export const resolveIdentityOtpRoute = (
  response: Pick<KycStatus, 'status' | 'account_setup_state' | 'tracking_id' | 'using_bvn' | 'otp_destination_kind'>,
  fallbackKind: IdentityOtpKind,
): { kind: IdentityOtpKind; trackingId: string } | null => {
  if (!isAccountOtpPending(response) || !response.tracking_id) return null;
  const kind = identityOtpKind(response, fallbackKind);
  return { kind, trackingId: String(response.tracking_id) };
};

/** An explicit provider challenge has no bank tracking reference. */
export const resolveOwnershipOtpRoute = (
  response: Pick<KycStatus, 'success' | 'otp_required' | 'tracking_id' | 'identity_verification_provider'>,
): { trackingId: string } | null => {
  if (response.success === false || response.otp_required !== true) return null;
  if (response.identity_verification_provider === 'prembly') return { trackingId: '' };
  return response.tracking_id ? { trackingId: String(response.tracking_id) } : null;
};

export const classifyKycResponse = (response: {
  success?: boolean;
  pending?: boolean;
  identity_review_required?: boolean;
} & Partial<Record<KycVerificationFlag, boolean>>, requiredFlags: KycVerificationFlag[] = []): KycResponseKind => {
  if (response.pending) return 'pending';
  if (response.identity_review_required) return 'review';
  if (response.success && requiredFlags.length && !requiredFlags.every((flag) => response[flag] === true)) return 'unverified';
  return response.success ? 'success' : 'error';
};

export const kycService = {
  // `background` for the screen's own polling: it must not count as the customer
  // using the app, or a KYC screen left open would never reach the idle lock.
  getStatus: (options?: { background?: boolean }) => (options?.background
    ? apiJson<KycStatus>(EP.kyc.status, {}, undefined, { background: true })
    : apiJson<KycStatus>(EP.kyc.status)),
  startEmail: (email: string, proof?: { current_password?: string; transaction_pin?: string }) =>
    apiJson<KycStatus>(EP.auth.emailVerifyStart, { email, ...proof }),
  confirmEmail: (otp: string) => apiJson<KycStatus>(EP.auth.emailVerifyConfirm, { otp }),
  startBvn: (bvn: string) => apiJson<KycStatus>(EP.kyc.bvnStart, { bvn }),
  confirmBvn: (trackingId: string, otp: string) =>
    apiJson<KycStatus>(EP.kyc.bvnConfirm, { ...(trackingId ? { tracking_id: trackingId } : {}), otp }),
  resendBvn: (trackingId: string, bvn: string = '') => trackingId
    ? walletService.resendWemaOtp(trackingId)
    : apiJson<KycStatus>(EP.kyc.bvnStart, { bvn }),
  startNin: (nin: string) => apiJson<KycStatus>(EP.kyc.nin, { nin }),
  confirmNin: (trackingId: string, otp: string) =>
    apiJson<KycStatus>(EP.kyc.ninConfirm, { ...(trackingId ? { tracking_id: trackingId } : {}), otp }),
  resendNin: (trackingId: string, nin: string = '') => trackingId
    ? walletService.resendWemaOtp(trackingId)
    : apiJson<KycStatus>(EP.kyc.nin, { nin }),
  verifyNin: (nin: string, ninImage: string) => apiJson<KycStatus>(EP.kyc.nin, { nin, nin_image: ninImage }),
  verifyAddress: (address: ResidentialAddress, document?: string) => {
    const fullAddress = address.fullAddress || [
      [address.buildingNumber, address.apartment, address.street].filter(Boolean).join(' '),
      address.city,
      address.state,
    ].filter(Boolean).join(', ');
    return apiJson<KycStatus>(EP.kyc.address, {
      residentialAddress: { ...address, country: address.country || 'Nigeria', fullAddress },
      ...(document ? { document } : {}),
    });
  },
  /** Keeps the sign-up address. Saving it verifies nothing (Tier 3 is separate). */
  saveAddress: (address: { house_number: string; street: string; state: string; lga: string }) =>
    apiJson<ApiResult<{ address?: string }>>(EP.kyc.addressSave, address),
  startIdentityFace: (identity: { bvn?: string; nin?: string }) =>
    apiJson<KycStatus & { url?: string; session?: string; expires_in?: number }>(
      EP.kyc.identityFaceStart,
      { ...identity, prefer_face: true },
    ),
  getIdentityFaceStatus: (session: string) =>
    apiJson<KycStatus & { status?: string }>(EP.kyc.identityFaceStatus, { session }),
  // The route out of `upgrade_required`. startNin/startBvn cannot finish an
  // account the bank has already opened — they come back with that flag and
  // nothing else will move the customer forward.
  upgradeTier2: (bvn: string, nin: string, liveImage: string, livenessToken?: string) =>
    walletService.upgradeTier2(bvn, nin, liveImage, livenessToken),
  /** Sign-up: send the NIN and face check with the BVN to the bank, in the
   *  background. The account stays on Tier 1 until the customer taps Tier 2
   *  (claimTier), however soon the bank confirms (Zitch's own limiter). */
  sendTier2AtSignup: (bvn: string, nin: string, liveImage: string, livenessToken?: string) =>
    walletService.upgradeTier2(bvn, nin, liveImage, livenessToken, true),
  /** The address as its own Tier 3 request to the bank. Saves it too; with no
   *  account number yet it is only saved (`sent: false`). Tier 3 applies when
   *  the customer taps it after the bank verified the address, never from this. */
  sendTier3: (address: { house_number: string; street: string; state: string; lga: string }) =>
    apiJson<ApiResult<{ sent?: boolean; tier3_state?: string; address?: string }>>(EP.kyc.tier3Send, address),
  /** Verify Tier 2/3 on Account limits. Never sends anything new to the bank. */
  claimTier: (tier: 2 | 3) => apiJson<TierClaim>(EP.kyc.claim, { tier }),
  /** The Tier 2 live face check (FaceLivenessModal): nothing reaches the bank. */
  checkTier2Face: (frames: string[], turns: string[]) => walletService.checkTier2Face(frames, turns),
};

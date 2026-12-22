#!/usr/bin/env bash
# Render pre-deploy step for the API (render.yaml preDeployCommand). Make
# executable: chmod +x predeploy.sh
#
# Render runs this only after build.sh has succeeded, on the built release and
# with the service's environment, and before that release takes traffic. A
# non-zero exit fails the deploy and the previous release keeps serving. This is
# the one place the shared database is changed during a deploy: the WhatsApp
# worker and the scheduler cron never migrate, they wait for this step
# (wait_for_migrations) and re-check before starting (migrate --check).
#
# The previous release is still serving while this runs, so migrations must stay
# backward compatible with it (expand first, contract in a later release).
set -o errexit

# Render resumes every service at once after a suspension, and on 1 Dec 2026 the
# deploy reached PostgreSQL while it was still refusing connections and failed.
python manage.py wait_for_database --timeout 300 --interval 5
# Migration 0004 makes one card per user a database invariant. Detect legacy
# duplicates first so the deploy stops with actionable, non-sensitive evidence
# rather than failing while adding the constraint. The migration repeats the
# check to close the race between this preflight and schema application.
python manage.py audit_card_uniqueness
python manage.py migrate --no-input
# Explicit operator write-off of one already isolated archived liability.
# Original evidence is retained. Repeats are idempotent; clear after use.
case "${ZITCH_RETIRED_FUNDING_WRITE_OFF_MODE:-off}" in
  off|"") ;;
  preview|apply)
    WRITE_OFF_FLAGS=()
    if [ "$ZITCH_RETIRED_FUNDING_WRITE_OFF_MODE" = "apply" ]; then
      WRITE_OFF_FLAGS=(--apply)
    fi
    python manage.py write_off_retired_funding "${WRITE_OFF_FLAGS[@]}" \
      --user-id "${ZITCH_RETIRED_FUNDING_WRITE_OFF_USER:?}" \
      --expected-amount "${ZITCH_RETIRED_FUNDING_WRITE_OFF_AMOUNT:?}" \
      --operator-reference "${ZITCH_RETIRED_FUNDING_WRITE_OFF_REFERENCE:?}"
    ;;
  *) echo "==> Invalid retired funding write-off mode" >&2; exit 1 ;;
esac
# Explicit, one-shot Flow administration for plans without a shell. Draft
# preparation and publication are separate operations; neither selects the
# customer Flow ID. Missing/incorrect review inputs stop the candidate deploy.
if [ -n "${WHATSAPP_FLOW_DEPLOY_OPERATION:-}" ]; then
  python manage.py deploy_whatsapp_flow
fi
# Read-only, redacted evidence for operators while public maintenance is on.
# This reports configuration gaps; it cannot authorize release or change funds.
python manage.py partnership_diagnostics
# Optional incident evidence for a bounded set of internal user IDs. The command
# reads bank statements and local history only, prints redacted summaries, and
# never changes balances, checkpoints, KYC state or payment outcomes. Clear the
# selector after collecting evidence so routine deploys do not repeat bank reads.
if [ -n "${ZITCH_RECONCILIATION_EVIDENCE_USERS:-}" ]; then
  python manage.py reconciliation_evidence \
    --user-ids "$ZITCH_RECONCILIATION_EVIDENCE_USERS" --days 90 --max-rows 50 \
    || echo "==> Reconciliation evidence unavailable; launch review remains open."
fi
python manage.py seed_plans

# Map Wema's VAS catalogue onto our seeded plans, when asked to.
#
# Same reason as the operator bootstrap below: there is no shell on this plan, so
# a deploy is the only place a one-off management command can run against the
# production database with the live keys. Gated on an env var rather than run
# every time: data plans are imported from the bank's own list, but bouquets and
# distributors are a NAME MATCH against its catalogue, and a wrong match routes
# somebody's meter number to the wrong distributor — it wants reading before it is
# trusted, not repeating unattended.
#
#   SEED_WEMA_CATALOGUE=dry   report the matches, write nothing
#   SEED_WEMA_CATALOGUE=billers|data|cable|all   write that catalogue
#
# Never fatal. errexit is on, so an unreachable catalogue or a rail hiccup would
# otherwise fail the deploy and take the API down with it — a VAS mapping is not
# worth an outage. An unmapped service is simply not on sale (the purchase is
# refused before any debit) rather than silently fulfilled on another rail.
case "${SEED_WEMA_CATALOGUE:-}" in
  "") ;;
  dry) python manage.py seed_wema_plans --dry-run || echo "==> catalogue dry-run failed (ignored)" ;;
  all) python manage.py seed_wema_plans || echo "==> catalogue sync failed (ignored)" ;;
  billers|data|cable)
    python manage.py seed_wema_plans --only "$SEED_WEMA_CATALOGUE" \
      || echo "==> catalogue sync failed (ignored)" ;;
  *) echo "==> WARNING: SEED_WEMA_CATALOGUE='$SEED_WEMA_CATALOGUE' is not a known value; skipping." ;;
esac

# Auto-provision a super_admin operator from env vars (Render free tier has no
# shell, so this is the only way to bootstrap admin access without one). Skipped
# when DJANGO_SUPERUSER_PASSWORD is unset, and idempotent: seed_ops leaves an
# operator that exists as it is. This prevents an old Render secret from undoing
# a password rotation, or bringing back an operator the owner switched off, on
# every deploy. An explicit one-deploy recovery reset is available below.
if [ -n "${DJANGO_SUPERUSER_PASSWORD:-}" ]; then
  ADMIN_USERNAME="${DJANGO_SUPERUSER_USERNAME:-admin}"
  PASSWORD_MODE="--preserve-existing-password"
  if [ "${DJANGO_SUPERUSER_RESET_PASSWORD:-false}" = "true" ]; then
    PASSWORD_MODE=""
    echo "==> WARNING: Explicit operator password recovery reset requested. Set DJANGO_SUPERUSER_RESET_PASSWORD=false immediately after this deploy."
  fi
  # The password is passed by variable NAME and read from the environment by
  # seed_ops. Never pass "$DJANGO_SUPERUSER_PASSWORD" as an argument: argv is
  # visible to every other process on the instance (ps, /proc/<pid>/cmdline).
  python manage.py seed_ops \
    --username "$ADMIN_USERNAME" \
    --role super_admin \
    --password-env DJANGO_SUPERUSER_PASSWORD \
    --email "${DJANGO_SUPERUSER_EMAIL:-admin@zitch.ng}" \
    $PASSWORD_MODE
  echo "==> Operator bootstrap OK. Sign in at /portal/ as '$ADMIN_USERNAME' (or its email) with DJANGO_SUPERUSER_PASSWORD."
else
  # Loud on purpose. This used to skip in silence, which is indistinguishable in
  # the deploy log from a successful bootstrap — so the first sign anything was
  # wrong was being unable to log in, with nothing to point at.
  echo "==> WARNING: DJANGO_SUPERUSER_PASSWORD is not set."
  echo "==>          Skipping admin bootstrap: NO account is created, and /admin/"
  echo "==>          will reject every login. Set DJANGO_SUPERUSER_PASSWORD (and"
  echo "==>          optionally DJANGO_SUPERUSER_USERNAME, default 'admin') in the"
  echo "==>          Render dashboard, then redeploy. Re-running is safe: the"
  echo "==>          account is created on the next deploy. For recovery of an"
  echo "==>          existing operator, set DJANGO_SUPERUSER_RESET_PASSWORD=true"
  echo "==>          for one deploy only, then return it to false."
fi

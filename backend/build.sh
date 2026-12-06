#!/usr/bin/env bash
# Render build step. Make executable: chmod +x build.sh
#
# Build only: install dependencies and collect static files. Nothing here may
# touch the database. Render runs the build while the previous release is still
# serving, and a later step of the deploy can still fail, so a schema change
# made here would reach the live ledger for a release that never ships.
#
# Everything that reads or writes the database (the card-uniqueness preflight,
# migrations, seeding, the operator bootstrap and the one-shot operator hooks)
# lives in predeploy.sh, which render.yaml runs as the API's preDeployCommand:
# after this build has succeeded and before the new release takes traffic.
set -o errexit

pip install -r requirements.txt
python manage.py collectstatic --no-input

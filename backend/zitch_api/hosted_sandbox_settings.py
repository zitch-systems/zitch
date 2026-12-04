"""Settings entry point used only by the isolated Render test service."""
from .settings import *  # noqa: F401,F403

ROOT_URLCONF = "zitch_api.hosted_sandbox"

# Every tester intentionally shares one synthetic wallet. Production's fraud
# velocity brake would therefore combine unrelated sandbox clicks and lock the
# next tester out after 20 purchases. Keep the sandbox endpoint/access-code
# rate limits, but remove this account-level production control here only.
VELOCITY_MAX_OUT_10MIN = 0

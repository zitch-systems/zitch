"""Settings entry point used only by the isolated Render test service."""
from .settings import *  # noqa: F401,F403

ROOT_URLCONF = "zitch_api.hosted_sandbox"

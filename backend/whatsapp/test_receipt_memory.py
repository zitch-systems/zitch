"""Drawing receipts must not leave the process bigger each time.

On 28 December 2026 the bot worker was killed at its 512 MB limit while it sent a
credit alert. Receipts were already drawn one at a time, but the memory of each
drawing stayed with the process, on whichever alert thread had drawn it: 180 MB,
313 MB, 386 MB, then one more receipt.
"""
import os
import secrets
import subprocess
import sys
from pathlib import Path
from unittest import skipUnless
from unittest.mock import patch

from django.test import SimpleTestCase

from common import memory

#: Eight receipts on eight threads in a process of its own, as the worker does it.
#: Prints how many MB the process kept.
_DRAW = """
import django; django.setup()
import threading
from whatsapp.receipt import render_receipt

def held():
    with open("/proc/self/status") as status:
        return next(int(line.split()[1]) for line in status if line.startswith("VmRSS")) // 1024

def draw(ref):
    render_receipt("Credit received", [("From", "ADA EXAMPLE"), ("Amount", "N100.00")], ref)

draw("WARM")
before = held()
turn = [threading.Event() for _ in range(9)]
done = threading.Event()

def alert(i):
    turn[i].wait()
    draw(f"REF{i}")
    turn[i + 1].set()
    done.wait()

threads = [threading.Thread(target=alert, args=(i,)) for i in range(8)]
for t in threads:
    t.start()
turn[0].set()
turn[8].wait()
print("KEPT", held() - before)
done.set()
"""


def _draw_env() -> dict:
    """A settings environment the drawing process can boot on, whatever ours is.

    SQLite is named explicitly with DEBUG on, which is the one combination the
    money-ledger guard allows off a real DATABASE_URL; nothing here touches a
    database anyway, because drawing a receipt does not.
    """
    env = os.environ.copy()
    for key in ("DATABASE_URL", "RENDER", "RENDER_EXTERNAL_HOSTNAME"):
        env.pop(key, None)
    env.update({
        "DJANGO_SETTINGS_MODULE": "zitch_api.settings",
        "DJANGO_SECRET_KEY": secrets.token_urlsafe(48),
        "DJANGO_DEBUG": "true",
        "DJANGO_ALLOW_SQLITE": "true",
        "DJANGO_REQUIRE_SHARED_CACHE": "false",
        "DJANGO_ALLOWED_HOSTS": "testserver",
        "WHATSAPP_MODE": "disabled",
    })
    return env


class ReceiptMemoryTests(SimpleTestCase):

    @skipUnless(sys.platform == "linux", "reads /proc and needs glibc")
    def test_eight_receipts_on_eight_threads_leave_little_behind(self):
        # The drawing runs in a process of its own, so it boots Django itself and
        # needs a settings environment of its own. Inheriting ours passed only
        # where the shell already held a full one — CI, which sets the secret key
        # and GITHUB_ACTIONS — and failed everywhere else with a settings error
        # dressed up as a memory result. What is asserted is the memory, so the
        # environment is given here rather than assumed. See
        # zitch_api/test_database_settings.py, which does the same.
        out = subprocess.run([sys.executable, "-c", _DRAW], capture_output=True, text=True, timeout=120,
                             cwd=Path(__file__).resolve().parents[1], env=_draw_env())
        kept = [line for line in out.stdout.splitlines() if line.startswith("KEPT")]
        self.assertTrue(kept, out.stderr[-2000:])
        self.assertLess(int(kept[0].split()[1]), 40)

    def test_a_system_without_glibc_is_left_as_it_is(self):
        with patch.object(memory.ctypes, "CDLL", side_effect=OSError("no such library")):
            self.assertFalse(memory.return_large_buffers())

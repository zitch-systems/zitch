#!/usr/bin/env python3
"""Mark zitch.ng's own CSS and JS with their content, so an edit reaches everyone at once.

Browsers keep them for hours. The pages ask for site.css?v=<start of the file's SHA-256>,
which changes whenever the file does.

    python3 scripts/stamp-landing.py            after editing any of them
    python3 scripts/stamp-landing.py --check    fails if a page is out of date (CI)
"""
import hashlib
import pathlib
import re
import sys

SITE = pathlib.Path(__file__).resolve().parent.parent / "landing"
FILES = ("site.css", "home.css", "app.css", "stories.css", "site.js", "account.js", "chat.js", "app.js", "stories.js")


def stamped(html: str) -> str:
    for name in FILES:
        if not (SITE / name).is_file():
            continue
        mark = hashlib.sha256((SITE / name).read_bytes()).hexdigest()[:8]
        html = re.sub(rf'((?:href|src)="/?{re.escape(name)})(?:\?v=\w*)?"', rf'\1?v={mark}"', html)
    return html


def main() -> int:
    old = []
    for page in sorted(SITE.glob("*.html")):
        html = page.read_text(encoding="utf-8")
        new = stamped(html)
        if new != html:
            old.append(page.name)
            if "--check" not in sys.argv:
                page.write_text(new, encoding="utf-8")
    if old and "--check" in sys.argv:
        print("Out of date: " + ", ".join(old) + ". Run: python3 scripts/stamp-landing.py")
        return 1
    print("Updated: " + ", ".join(old) if old else "Every page is up to date.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

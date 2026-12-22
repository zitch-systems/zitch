"""No pattern in this code may take cubic time, or worse, to refuse a message.

The web service is one process, and Python's pattern matcher lets no other thread run
while it works. When several parts of a pattern can take the same characters, it tries
every way of sharing them out before it gives up: "send ada", 100 spaces, "1", 100
spaces and an "x" took over two seconds, and a full-length message of that kind would
have stopped the app, the bank's callbacks and every chat for hours. Any customer could
have sent it.

This reads the structure of every pattern and works out how its time grows with a long
run of one character, so it needs no luck in guessing the message.
"""
import ast
import importlib
import re
from pathlib import Path
from re import _compiler, _constants as C, _parser

from django.test import SimpleTestCase

BACKEND = Path(__file__).resolve().parent.parent
#: Every ASCII character, and a letter, a sign and a space from outside it.
CHARACTERS = [chr(n) for n in range(128)] + ["\u00e9", "\u20a6", "\u00a0"]
#: A repeat that stops before this many only makes a pattern slower by a fixed amount.
LONG = 25
ENDLESS = 99
ONE = {C.LITERAL, C.NOT_LITERAL, C.ANY, C.IN, C.CATEGORY, C.RANGE}
REPEATS = {C.MAX_REPEAT, C.MIN_REPEAT, C.POSSESSIVE_REPEAT}
NONE = dict.fromkeys(CHARACTERS, 0)

#: The file and the variable or function a pattern is in, and why it is safe there.
SHORT_TEXT_ONLY = {
    "whatsapp/router_tail.py _SEND_NAME_AMOUNT": "_named_send gives it 200 characters at most",
}
#: Put together from values known only when it is used. A new one has to be read by a
#: person: can several parts of it take the same characters?
BUILT_WHEN_USED = {
    "utility/data_bundles.py _tidy": "a network's name or a fixed word",
    "utility/views.py _identifier": "one run of digits",
    "wallet/management/commands/reconciliation_evidence.py _category": "a fixed word",
    "whatsapp/flows.py _parse_signed_handle": "64 characters at most",
    "whatsapp/router.py _answers_the_question": "a number of one or two digits",
    "whatsapp/router_tail.py without_lead": "a fixed sentence",
    "whatsapp/router_tail.py lookup_hints": "_KIND_HINT, checked below",
}


class _Growth:
    """How many parts of a pattern in a row can share one run of a character. That many,
    plus one when a search may start anywhere in the run, is the power of the run's
    length its time grows with. ENDLESS: it doubles with every character or two."""

    def __init__(self, pattern: str, flags: int = 0, anywhere: bool = True):
        self.tree = _parser.parse(pattern, flags)
        self.flags = self.tree.state.flags
        self.groups: dict = {}
        self.accepts: dict = {}
        self.worst, self.character = 0, ""
        starts = set(CHARACTERS) if anywhere else set()
        if len(self.tree) and self.tree[0] in ((C.AT, C.AT_BEGINNING), (C.AT, C.AT_BEGINNING_STRING)):
            starts &= {"\n"} if self.flags & re.MULTILINE else set()
        self.walk(self.tree, {c: int(c in starts) for c in CHARACTERS})

    def matching(self, item) -> set:
        if id(item) not in self.accepts:
            compiled = _compiler.compile(_parser.SubPattern(self.tree.state, [item]), self.flags)
            self.accepts[id(item)] = {c for c in CHARACTERS if compiled.fullmatch(c)}
        return self.accepts[id(item)]

    def widths(self, items, character):
        """(fewest, most) of `character` that `items` can be made of with nothing else in
        between, or None when they need something else."""
        fewest = most = 0
        for item in items:
            op, arg = item
            low = high = 0
            if op in ONE:
                if character not in self.matching(item):
                    return None
                low = high = 1
            elif op in REPEATS:
                inside = self.widths(arg[2], character)
                if inside is None and arg[0]:
                    return None
                if inside:
                    low, high = inside[0] * arg[0], inside[1] * min(arg[1], ENDLESS)
            elif op in (C.SUBPATTERN, C.ATOMIC_GROUP, C.GROUPREF):
                inside = self.widths({C.SUBPATTERN: lambda: arg[3], C.ATOMIC_GROUP: lambda: arg,
                                      C.GROUPREF: lambda: self.groups.get(arg, ())}[op](), character)
                if inside is None:
                    return None
                low, high = inside
            elif op is C.BRANCH:
                options = [found for option in arg[1] if (found := self.widths(option, character))]
                if not options:
                    return None
                low, high = min(o[0] for o in options), max(o[1] for o in options)
            fewest, most = fewest + low, most + high
        return fewest, most

    def walk(self, items, run: dict) -> dict:
        """`run`: how many parts already share a run of each character that ends here."""
        for item in items:
            op, arg = item
            if op in ONE:
                run = {c: n if c in self.matching(item) else 0 for c, n in run.items()}
            elif op in REPEATS:
                run = self.repeat(op, *arg, run)
            elif op is C.SUBPATTERN:
                self.groups[arg[0]] = arg[3]
                run = self.walk(arg[3], run)
            elif op is C.GROUPREF:
                run = self.walk(self.groups.get(arg, ()), run)
            elif op is C.ATOMIC_GROUP:
                run = self.walk(arg, run)
            elif op is C.BRANCH:
                ends = [self.walk(option, run) for option in arg[1]]
                run = {c: max(end[c] for end in ends) for c in run}
            elif op in (C.ASSERT, C.ASSERT_NOT):
                self.walk(arg[1], NONE)
            for character, parts in run.items():
                if parts > self.worst:
                    self.worst, self.character = parts, character
        return run

    def repeat(self, op, low, high, body, run: dict) -> dict:
        if high < LONG:
            taken = self.walk(body, run)
            return {c: max(n, taken[c]) for c, n in run.items()} if low == 0 else taken
        self.walk(body, NONE)
        keeps, after = op is C.POSSESSIVE_REPEAT, {}      # it never gives back what it took
        for c, parts in run.items():
            found = self.widths(body, c)
            if not found or not found[1]:
                after[c] = parts if low == 0 else 0
            elif found[0] != found[1] and not keeps:
                after[c] = ENDLESS                        # each round may take one or several
            else:
                after[c] = parts + (parts > 0 or not keeps)
        return after


def growth(pattern: str, flags: int = 0, anywhere: bool = True) -> int:
    return _Growth(pattern, flags, anywhere).worst


#: Where each function takes its flags, and whether it searches the whole text.
USES = {"compile": (1, True), "search": (2, True), "findall": (2, True), "finditer": (2, True),
        "split": (3, True), "sub": (4, True), "subn": (4, True), "match": (2, False), "fullmatch": (2, False)}
#: A file that another one runs as part of itself.
RUN_BY = {"whatsapp/router_tail.py": "whatsapp.router"}


def _names(name: str) -> dict:
    try:
        return dict(vars(importlib.import_module(RUN_BY.get(name) or name[:-3].replace("/", "."))), re=re)
    except ModuleNotFoundError:     # gunicorn.conf.py is read by gunicorn itself
        return {"re": re}


def patterns():
    """(line, file and name, pattern or None, flags, searched) for each one in the code."""
    for path in sorted(BACKEND.rglob("*.py")):
        file = path.relative_to(BACKEND).as_posix()
        if ("/test" in f"/{file}" or "/migrations/" in file or "/." in f"/{file}"
                or file.startswith(("staticfiles/", "venv/")) or file in {"e2e_smoke.py", "manage.py"}):
            continue
        source = path.read_text(encoding="utf-8-sig")
        if "re." not in source:
            continue
        tree, names = ast.parse(source), None
        called = {id(node.value): node.targets[0].id for node in tree.body
                  if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)}
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                called.update((id(inside), node.name) for inside in ast.walk(node))
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.args
                    and isinstance(node.func.value, ast.Name) and node.func.value.id in ("re", "_re")
                    and node.func.attr in USES):
                continue
            names = names or _names(file)
            place, searched = USES[node.func.attr]
            flags = next((k.value for k in node.keywords if k.arg == "flags"), None)
            flags = flags or (node.args[place] if len(node.args) > place else None)
            where, name = f"{file}:{node.lineno}", f"{file} {called.get(id(node), '')}".strip()
            try:
                # Our own source, read from this folder: the expression its module runs.
                pattern, *given = [eval(compile(ast.Expression(part), where, "eval"), names)
                                   for part in (node.args[0], flags) if part is not None]
            except NameError:
                yield where, name, None, 0, searched
                continue
            if isinstance(pattern, str):
                yield where, name, pattern, int(given[0]) if given else 0, searched


class SlowPatternTests(SimpleTestCase):
    def test_the_check_knows_a_slow_pattern_from_a_quick_one(self):
        for pattern, anywhere, expected in (
                (r"a+b", False, 1), (r"a+b", True, 2), (r"^a+b", True, 1), (r"a{1,9}b", True, 1),
                (r"\s*(\d{10})\s*([^()]*?)\s*(?:\(([^)]*)\))?\s*$", False, 4),
                (r"[ \t]*(?:[-*]|\d+[.)])?[ \t]*\**[ \t]*ACCOUNT", True, 4),
                (r"[ \t]*+(?:[-*]|\d++[.)])?+[ \t]*+\**+[ \t]*+ACCOUNT", False, 0),
                (r"send\s+(?:(?:the|my)\s+)?.{1,60}?\s+to", False, 3),
                (r"(?:a|b)+c", False, 1), (r"\d(?:[ -]?\d){6,}x", False, 1), (r"(\d+)-\1x", False, 1),
                (r"(?:a+)+b", False, ENDLESS), (r"(?:aa?)*b", False, ENDLESS), (r"(?:ab|a|aa)*c", False, ENDLESS),
                (r"(?:\d{1,3},?)+x", False, ENDLESS), (r"(\w+\s?)*$", False, ENDLESS), (r"(?:\w++\s)*$", False, 0)):
            with self.subTest(pattern=pattern):
                self.assertEqual(growth(pattern, 0, anywhere), expected)

    def test_no_pattern_shares_one_run_between_three_parts(self):
        slow, unread, seen = {}, {}, 0
        for where, name, pattern, flags, searched in patterns():
            seen += 1
            if pattern is None:
                if name not in BUILT_WHEN_USED:
                    unread[where] = name
            elif name not in SHORT_TEXT_ONLY and (found := _Growth(pattern, flags, searched)).worst > 2:
                slow[where] = f"{found.worst} parts can share a run of {found.character!r}: {pattern[:150]}"
        self.assertGreater(seen, 300)
        self.assertEqual(slow, {}, "Let each part keep what it takes (\\s*+), or cut the text first and say "
                                   "where in SHORT_TEXT_ONLY.")
        self.assertEqual(unread, {}, "Read these and add them to BUILT_WHEN_USED.")

        from whatsapp.router import _KIND_HINT
        for kind, pattern in _KIND_HINT:
            self.assertLess(growth(pattern), 3, kind)

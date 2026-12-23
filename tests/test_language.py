# SPDX-License-Identifier: MPL-2.0
"""Check that every user-visible text in the static viewer exists in both English and Polish."""

import re
import unittest
from html.parser import HTMLParser
from pathlib import Path

STATIC = Path(__file__).resolve().parent.parent / "remote_tabs" / "static"
NEUTRAL_HTML = {"Remote Tabs", "Wikipedia", "Onet", "MDN", "+120 ms", "OK", "Firefox"}
NEUTRAL_JS = {"", "Firefox", "Firefox ", "OK", "0/0", "…", r"\u00a0"}
POLISH = re.compile(r"[ąćęłńóśźżĄĆĘŁŃÓŚŹŻ]")
TOKEN = re.compile(
    r"'(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\"|//[^\n]*|/\*[\s\S]*?\*/"
)


def strip_comments(source):
    return TOKEN.sub(lambda m: "" if m.group(0).startswith("/") else m.group(0), source)


def extract_t_calls(source):
    """Return (calls, outside) where each call is (start, end, args_text) and outside replaces them."""
    calls = []
    pos = 0
    out = []
    for m in re.finditer(r"(?<![.\w$])t\(", source):
        if m.start() < pos:
            continue
        i = m.end()
        depth = 1
        quote = None
        while i < len(source) and depth:
            ch = source[i]
            if quote:
                if ch == "\\":
                    i += 1
                elif ch == quote:
                    quote = None
            elif ch in ("'", '"', "`"):
                quote = ch
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            i += 1
        if depth != 0:
            raise AssertionError(f"Unclosed t(...) at offset {m.start()}")
        out.append(source[pos : m.start()])
        out.append("T_CALL")
        calls.append(source[m.end() : i - 1])
        pos = i
    out.append(source[pos:])
    return calls, "".join(out)


def split_args(text):
    args = []
    start = 0
    depth = 0
    quote = None
    i = 0
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == "\\":
                i += 1
            elif ch == quote:
                quote = None
        elif ch in ("'", '"', "`"):
            quote = ch
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif ch == "," and depth == 0:
            args.append(text[start:i].strip())
            start = i + 1
        i += 1
    args.append(text[start:].strip())
    return args


class ViewerLanguage(unittest.TestCase):
    def test_html_has_no_single_language_text(self):
        """embedded.html must not contain untranslated text or labels."""
        stray = []

        class Checker(HTMLParser):
            def handle_starttag(self, tag, attrs):
                for name, value in attrs:
                    if name in ("title", "aria-label", "placeholder", "alt") and value not in NEUTRAL_HTML:
                        stray.append(f"<{tag} {name}={value!r}>")

            def handle_data(self, data):
                text = data.strip()
                if text and text not in NEUTRAL_HTML:
                    stray.append(repr(text))

        Checker().feed((STATIC / "embedded.html").read_text("utf-8"))
        self.assertEqual(stray, [], f"Untranslated HTML text: {stray}")

    def test_js_texts_are_bilingual(self):
        """Every t(en, pl) call must provide both languages, and no visible UI string may bypass t()."""
        sink = re.compile(
            r"""(?:
                \breport\(\s*
                | \bitem\(\s*
                | \.setAttribute\(\s*['"]aria-label['"]\s*,\s*
                | \.(?:textContent|title|placeholder)\s*=\s*
            )(['"])((?:\\.|(?!\1)[^\\])*)\1""",
            re.VERBOSE,
        )
        total = 0
        for path in sorted(STATIC.glob("*.js")):
            code = strip_comments(path.read_text("utf-8"))
            calls, outside = extract_t_calls(code)
            total += len(calls)
            for call in calls:
                args = split_args(call)
                self.assertEqual(len(args), 2, f"{path.name}: expected 2 args in t({call})")
                en, pl = args
                self.assertTrue(en and pl, f"{path.name}: empty arg in t({call})")
                self.assertNotEqual(en, pl, f"{path.name}: identical args in t({call})")
            self.assertIsNone(
                POLISH.search(outside),
                f"{path.name}: Polish text outside t(): {POLISH.search(outside)}",
            )
            for m in sink.finditer(outside):
                if m.group(2) not in NEUTRAL_JS:
                    self.fail(f"{path.name}: single-language UI text: {m.group(0)}")
        self.assertGreater(total, 50)

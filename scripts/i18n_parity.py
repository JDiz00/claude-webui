#!/usr/bin/env python3
"""i18n locale-parity guard for static/i18n.js.

Every non-English locale in the LOCALES object must define the same content
keys as `en`. When a feature adds an `en` key without translating it, the UI
silently falls back to English and the locale-coverage tests can go red.

This guard parses i18n.js with a COMMENT- and STRING-aware brace walk. The file
mixes indentation and contains apostrophes inside `//` comments, which desync a
naive extractor (the locale tests' own extractor has blind spots for this
reason). The walk below was validated to match Node's
`Object.keys(LOCALES[code])` exactly for every locale, so its view is the
runtime truth.

Usage:
    python3 scripts/i18n_parity.py            # --check (exit 1 on any gap/dup)
    python3 scripts/i18n_parity.py --check --quiet
    python3 scripts/i18n_parity.py --fix      # de-dup + add missing keys (en fallback)
"""
import argparse
import re
import sys
from pathlib import Path

I18N = Path(__file__).resolve().parent.parent / "static" / "i18n.js"
_HDR = re.compile(r"^  '?([A-Za-z][A-Za-z0-9_-]*)'?:\s*\{", re.M)
# Match a content key line `key: 'value',` but NOT a block header `code: {`
# (locale headers are object-valued; content values are strings).
_KEY = re.compile(r"^\s*([A-Za-z0-9_]+)\s*:(?!\s*\{)", re.M)
_KEY_LINE = re.compile(r"^\s*([A-Za-z0-9_]+)\s*:(?!\s*\{)")


def _match_close(src, open_idx):
    """Index of the '}' matching the '{' at open_idx — comment/string-aware."""
    i, n, depth = open_idx, len(src), 0
    in_s = in_d = in_b = lc = bc = esc = False
    while i < n:
        ch = src[i]
        two = src[i:i + 2]
        if esc:
            esc = False
            i += 1
            continue
        if lc:
            if ch == "\n":
                lc = False
            i += 1
            continue
        if bc:
            if two == "*/":
                bc = False
                i += 2
                continue
            i += 1
            continue
        if in_s:
            if ch == "\\":
                esc = True
            elif ch == "'":
                in_s = False
            i += 1
            continue
        if in_d:
            if ch == "\\":
                esc = True
            elif ch == '"':
                in_d = False
            i += 1
            continue
        if in_b:
            if ch == "\\":
                esc = True
            elif ch == "`":
                in_b = False
            i += 1
            continue
        if two == "//":
            lc = True
            i += 2
            continue
        if two == "/*":
            bc = True
            i += 2
            continue
        if ch == "'":
            in_s = True
        elif ch == '"':
            in_d = True
        elif ch == "`":
            in_b = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    raise SystemExit("i18n_parity: unbalanced braces in static/i18n.js")


def _spans(src):
    lm = re.search(r"\bLOCALES\s*=\s*\{", src)
    if not lm:
        raise SystemExit("i18n_parity: LOCALES object not found")
    locales_close = _match_close(src, lm.end() - 1)
    spans = {}
    for m in _HDR.finditer(src):
        if m.start() >= locales_close:
            break
        open_idx = src.index("{", m.end() - 1)
        spans[m.group(1)] = (open_idx, _match_close(src, open_idx))
    return spans


def _keys(src, span):
    return _KEY.findall(src[span[0] + 1:span[1]])


def analyze(src):
    """Return (en_content_keys, gaps{code:[missing]}, dups{code:[keys]})."""
    spans = _spans(src)
    en_content = [k for k in dict.fromkeys(_keys(src, spans["en"]))
                  if not k.startswith("_")]
    gaps, dups = {}, {}
    for code, span in spans.items():
        seen, dup = set(), []
        for k in _keys(src, span):
            if k in seen and k not in dup:
                dup.append(k)
            seen.add(k)
        if dup:
            dups[code] = dup
        if code != "en":
            missing = [k for k in en_content if k not in seen]
            if missing:
                gaps[code] = missing
    return en_content, gaps, dups


def do_check(quiet):
    _, gaps, dups = analyze(I18N.read_text(encoding="utf-8"))
    if not gaps and not dups:
        if not quiet:
            print("i18n_parity: all locales in parity, no duplicate keys. OK.")
        return 0
    if gaps:
        tot = sum(len(v) for v in gaps.values())
        print(f"i18n_parity: {tot} untranslated key(s) across {len(gaps)} locale(s):",
              file=sys.stderr)
        for c in sorted(gaps):
            extra = "..." if len(gaps[c]) > 6 else ""
            print(f"  {c}: missing {len(gaps[c])} -> {gaps[c][:6]}{extra}",
                  file=sys.stderr)
    if dups:
        print("i18n_parity: duplicate key(s) in "
              f"{ {c: len(v) for c, v in dups.items()} }", file=sys.stderr)
    print("Fix with: python3 scripts/i18n_parity.py --fix", file=sys.stderr)
    return 1


def do_fix(quiet):
    src = I18N.read_text(encoding="utf-8")
    spans = _spans(src)
    lines = src.split("\n")

    def line_of(off):
        return src.count("\n", 0, off)

    bl = {c: (line_of(s), line_of(e)) for c, (s, e) in spans.items()}
    en_s, en_e = bl["en"]
    en_last = {}
    for li in range(en_s, en_e):
        m = _KEY_LINE.match(lines[li])
        if m:
            en_last[m.group(1)] = lines[li]
    en_content = [k for k in dict.fromkeys(en_last) if not k.startswith("_")]

    delete, insert_before = set(), {}
    for code, (bs, be) in bl.items():
        occ = {}
        for li in range(bs + 1, be):
            m = _KEY_LINE.match(lines[li])
            if m:
                occ.setdefault(m.group(1), []).append(li)
        for lis in occ.values():
            delete.update(lis[:-1])  # keep last occurrence (runtime winner)
        if code != "en":
            missing = [k for k in en_content if k not in occ]
            if missing:
                insert_before.setdefault(be, []).extend(
                    "    " + en_last[k].strip() for k in missing)

    out = []
    for li, ln in enumerate(lines):
        if li in insert_before:
            out.extend(insert_before[li])
        if li in delete:
            continue
        out.append(ln)
    I18N.write_text("\n".join(out), encoding="utf-8")
    if not quiet:
        print(f"i18n_parity: removed {len(delete)} duplicate key line(s), added "
              f"{sum(len(v) for v in insert_before.values())} English-fallback "
              "key(s). Re-run --check to confirm.")
    return 0


def main():
    ap = argparse.ArgumentParser(description="i18n locale-parity guard")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--check", action="store_true", help="report gaps/dups (default)")
    g.add_argument("--fix", action="store_true", help="de-dup + add missing keys")
    ap.add_argument("--quiet", action="store_true")
    a = ap.parse_args()
    sys.exit(do_fix(a.quiet) if a.fix else do_check(a.quiet))


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Scan Markdown or plain text for em dash, prose arrows, and worm phrases.

Usage:
    python check_dewormer.py FILE [FILE ...] [--strict]
    python check_dewormer.py --diff [DIFF ...] [--strict]
    git diff | python check_dewormer.py --diff [--strict]

Each finding prints as FILE:LINE:COL plus family plus matched text. The
scanner skips fenced code blocks, inline code spans, HTML comments, YAML
frontmatter, URLs, and blockquote lines. Directory inputs scan contained
Markdown and text files. With no path input, standard input is read. The
--diff form reads unified diffs and scans added lines only. Exit status
is 0 unless --strict is set and at least one finding exists.
"""

import argparse
import os
import re
import sys

EM_DASH = "\u2014"
UNI_ARROW = "\u2192"

FENCE_RE = re.compile(r"^\s{0,3}(`{3,}|~{3,})(.*)$")
CODE_SPAN_RE = re.compile(r"(`+)(?!`)([\s\S]+?)(?<!`)\1(?!`)")
COMMENT_RE = re.compile(r"<!--[\s\S]*?-->")
URL_RE = re.compile(r"https?://\S+|www\.\S+")
ARROW_RE = re.compile(r"->|=>|\u2192")
HUNK_RE = re.compile(r"^@@\s+-\d+(?:,\d+)?\s+\+(\d+)(?:,(\d+))?\s+@@")

FAMILIES = {
    "code-speak": "1 Anthropomorphised code-speak",
    "spotlighting": "2 Self-important spotlighting",
    "candor": "3 Performative candor",
    "validation": "4 Unsolicited validation",
    "adverb": "5 Adverb inflation",
    "reframe": "6 Em-dash reframe",
    "hedging": "7 Hedging connective tissue",
    "metaphor": "8 Metaphor soup",
    "signoff": "9 Sign-off tics",
    "prose-arrow": "Prose arrow",
}

AP = r"['\u2019]"

WORM_SOURCE = [
    ("code-speak", r"\bload[-\s]bearing\b"),
    ("code-speak", r"\bfootgun\b"),
    ("code-speak", r"\bearn(?:s)?\s+its\s+(?:place|trust|keep)\b"),
    ("code-speak", r"\bthe\s+culprit\b"),
    ("code-speak", r"\bthe\s+offending\s+(?:line|code)\b"),
    ("code-speak", r"\bquietly\s+(?:drops?|swallows?|does|do)\b"),
    ("code-speak", r"\bbattle[-\s]tested\b"),
    ("code-speak", r"\blinchpin\b"),
    ("code-speak", r"\bworkhorse\b"),
    ("code-speak", r"\bheavy\s+lifting\b"),
    ("spotlighting", r"\bthat\s+(?:actually|really)\s+matters\b"),
    ("spotlighting", r"\bcrucially\b"),
    ("spotlighting", r"\bimportantly\b"),
    ("spotlighting", r"\bthe\s+crux\b"),
    ("spotlighting", r"\bbottom\s+line\b"),
    ("spotlighting", r"\bthe\s+key\s+insight\b"),
    ("spotlighting", r"\bthe\s+tell\b(?:\s+is\b)?"),
    ("spotlighting", r"\bthe\s+real\s+question\b"),
    ("spotlighting", r"\bwhy\s+this\s+matters\b"),
    ("spotlighting", r"\bthe\s+punchline\b"),
    ("spotlighting", r"\bthe\s+kicker\b"),
    ("candor", r"\bgrounded\s+in\b"),
    ("candor", r"\bhand[\s-]?wav\w*\b"),
    ("candor", r"\bthe\s+honest\s+(?:answer|version)\b"),
    ("candor", r"\bperiod\."),
    ("candor", r"\bmy\s+honest\s+(?:read|assessment)\b"),
    ("candor", r"\bthe\s+short\s+answer\b"),
    ("candor", r"\blet\s+me\s+be\s+(?:direct|blunt|honest)\b"),
    ("candor", r"\bfull\s+stop\."),
    ("candor", r"\breal\s+talk\b"),
    ("candor", r"\bstraight\s+answer\b"),
    ("candor", r"\bhere(?:" + AP + r"s|\s+is)\s+my\s+(?:honest\s+)?take\b"),
    ("candor", r"\blet\s+me\s+put\s+it\s+plainly\b"),
    ("validation", r"\b(?:great|good|excellent)\s+question\b"),
    ("validation", r"\b(?:great|good|nice)\s+catch\b"),
    ("validation", r"\bexactly\s+right\b"),
    ("validation", r"\byou(?:" + AP + r"re|\s+are)\s+right\s+to\b"),
    ("validation", r"\b(?:good|great)\s+instinct\b"),
    ("validation", r"\bspot\s+on\b"),
    ("validation", r"\byour\s+(?:instinct|intuition)\s+is\s+right\b"),
    ("validation", r"\b(?:valid|legitimate)\s+concern\b"),
    ("validation", r"\b(?:perfectly|totally)\s+reasonable\b"),
    ("validation", r"\bfair\s+point\b"),
    ("validation", r"\bthat(?:" + AP + r"s|\s+is)\s+fair\b"),
    ("validation", r"\byou(?:" + AP + r"re|\s+are)\s+absolutely\s+right\b"),
    ("adverb", r"\bactually\b"),
    ("adverb", r"\bgenuinely\b"),
    ("adverb", r"\bnuanced?\b"),
    ("adverb", r"\bempirically\b"),
    ("adverb", r"\barguably\b"),
    ("adverb", r"\bnotably\b"),
    ("adverb", r"\btellingly\b"),
    ("adverb", r"\bhonestly\b"),
    ("adverb", r"\bconcretely\b"),
    ("reframe", r"\bnot\s+just\b"),
    ("reframe", r"\bisn(?:" + AP + r"t|\s+not)\s+about\b[^.\n]{0,120}?\bit(?:" + AP + r"s|\s+is)\s+about\b"),
    ("reframe", r"\bisn(?:" + AP + r"t|\s+not)\b[^.\n]{0,80}?\u2014\s*it(?:" + AP + r"s|\s+is)\b"),
    ("hedging", r"\bworth\s+(?:noting|flagging|calling\s+out)\b"),
    ("hedging", r"\bif\s+anything\b"),
    ("hedging", r"\bit(?:" + AP + r"s|\s+is)\s+worth\b"),
    ("hedging", r"\bnon[\s-]?trivial\b"),
    ("hedging", r"\bthat\s+said\b"),
    ("hedging", r"\bhaving\s+said\s+that\b"),
    ("hedging", r"\bto\s+be\s+fair\b"),
    ("metaphor", r"\bhappy\s+path\b"),
    ("metaphor", r"\bgotchas?\b"),
    ("metaphor", r"\bblast\s+radius\b"),
    ("metaphor", r"\bsanity[\s-]+check\b"),
    ("metaphor", r"\bguardrails?\b"),
    ("metaphor", r"\borthogonal\b"),
    ("metaphor", r"\bescape\s+hatch\b"),
    ("metaphor", r"\bbelt[\s-]+and[\s-]+suspenders\b"),
    ("metaphor", r"\blandmines?\b"),
    ("metaphor", r"\bminefields?\b"),
    ("metaphor", r"\bspaghetti\b"),
    ("metaphor", r"\bsmoking\s+gun\b"),
    ("metaphor", r"\bchicken[\s-]+and[\s-]+egg\b"),
    ("metaphor", r"\bunder\s+the\s+hood\b"),
    ("metaphor", r"\bthe\s+plumbing\b"),
    ("signoff", r"\bverdict\s*:"),
    ("signoff", r"\bwant\s+me\s+to\b"),
    ("signoff", r"\bsay\s+the\s+word\b"),
    ("signoff", r"\bhappy\s+to\b"),
    ("signoff", r"\bjust\s+let\s+me\s+know\b"),
]

WORM_PATTERNS = [(fam, re.compile(pat, re.IGNORECASE)) for fam, pat in WORM_SOURCE]


def blank_match(text):
    return re.sub(r"[^\n]", " ", text)


def blank_comments(text):
    out = COMMENT_RE.sub(lambda m: blank_match(m.group(0)), text)
    idx = out.find("<!--")
    if idx != -1:
        out = out[:idx] + blank_match(out[idx:])
    return out


def blank_code_spans(text):
    return CODE_SPAN_RE.sub(lambda m: blank_match(m.group(0)), text)


def blank_urls(text):
    return URL_RE.sub(lambda m: " " * len(m.group(0)), text)


def blank_exempt_spans(text):
    out = blank_comments(text)
    out = blank_code_spans(out)
    out = blank_urls(out)
    return out


def fence_state(line, open_marker):
    m = FENCE_RE.match(line)
    if not m:
        return open_marker
    mark, rest = m.group(1), m.group(2)
    if open_marker is None:
        return mark
    if mark[0] == open_marker[0] and len(mark) >= len(open_marker) and not rest.strip():
        return None
    return open_marker


def fenced_lines(lines):
    skip = set()
    fence = None
    for i, line in enumerate(lines):
        was_open = fence is not None
        fence = fence_state(line, fence)
        if was_open or fence is not None:
            skip.add(i)
    return skip


def frontmatter_lines(lines):
    if not lines or lines[0].strip() != "---":
        return set()
    for i in range(1, len(lines)):
        s = lines[i].strip()
        if s == "---" or s == "...":
            return set(range(0, i + 1))
    return set()


def is_quote(line):
    return line.lstrip().startswith(">")


def scan_blanked_line(path, lineno, original, blanked):
    out = []
    for m in re.finditer(re.escape(EM_DASH), blanked):
        out.append((path, lineno, m.start() + 1, "reframe", EM_DASH))
    for m in ARROW_RE.finditer(blanked):
        out.append((path, lineno, m.start() + 1, "prose-arrow", m.group(0)))
    spans = []
    for fam, rx in WORM_PATTERNS:
        for m in rx.finditer(blanked):
            spans.append((m.start(), m.end(), fam, original[m.start():m.end()]))
    spans.sort(key=lambda s: (s[0], -(s[1] - s[0])))
    kept = []
    last_end = -1
    for s, e, fam, phrase in spans:
        if s < last_end:
            continue
        kept.append((path, lineno, s + 1, fam, phrase))
        last_end = e
    out.extend(kept)
    out.sort(key=lambda f: f[2])
    return out


def scan_text(path, text):
    lines = text.split("\n")
    skip = fenced_lines(lines) | frontmatter_lines(lines)
    blanked = blank_exempt_spans(text).split("\n")
    findings = []
    for i, line in enumerate(lines):
        if i in skip:
            continue
        if is_quote(line):
            continue
        b = blanked[i] if i < len(blanked) else ""
        findings.extend(scan_blanked_line(path, i + 1, line, b))
    return findings


def scan_file(path):
    with open(path, encoding="utf-8", errors="replace") as fh:
        text = fh.read()
    return scan_text(path, text)


def parse_diff(diff_text):
    files = []
    current = None
    new_lineno = 0
    for raw in diff_text.split("\n"):
        if raw.startswith("+++ "):
            p = raw[4:].strip().split("\t")[0]
            if p.startswith("b/"):
                p = p[2:]
            p = p.strip('"')
            if p == "/dev/null":
                current = None
            else:
                current = {"path": p, "rows": []}
                files.append(current)
            continue
        if raw.startswith("@@"):
            m = HUNK_RE.match(raw)
            if m:
                new_lineno = int(m.group(1))
            continue
        if current is None:
            continue
        if raw.startswith(" ") and len(raw) > 0:
            current["rows"].append((new_lineno, False, raw[1:]))
            new_lineno += 1
        elif raw.startswith("+") and not raw.startswith("+++"):
            current["rows"].append((new_lineno, True, raw[1:]))
            new_lineno += 1
        elif raw.startswith("-") and not raw.startswith("---"):
            continue
        elif raw == "":
            continue
    return files


def scan_diff_text(diff_text, label=None):
    findings = []
    for entry in parse_diff(diff_text):
        path = entry["path"]
        rows = entry["rows"]
        if not rows:
            continue
        texts = [r[2] for r in rows]
        skip = fenced_lines(texts)
        if rows[0][0] == 1 and texts and texts[0].strip() == "---":
            for i in range(1, len(texts)):
                s = texts[i].strip()
                if s == "---" or s == "...":
                    skip |= set(range(0, i + 1))
                    break
        blanked = blank_exempt_spans("\n".join(texts)).split("\n")
        for i, (ln, added, original) in enumerate(rows):
            if not added:
                continue
            if i in skip:
                continue
            if is_quote(original):
                continue
            b = blanked[i] if i < len(blanked) else ""
            findings.extend(scan_blanked_line(path, ln, original, b))
    if label is not None and not findings:
        return []
    return findings


def collect_files(inputs):
    out = []
    for item in inputs:
        if os.path.isdir(item):
            for root, _, names in os.walk(item):
                for n in sorted(names):
                    low = n.lower()
                    if low.endswith((".md", ".markdown", ".txt")):
                        out.append(os.path.join(root, n))
        else:
            out.append(item)
    return out


def format_finding(path, lineno, col, family, phrase):
    shown = phrase
    if len(shown) > 80:
        shown = shown[:77] + "..."
    return "%s:%d:%d: [%s] %r" % (path, lineno, col, family, shown)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Scan prose for em dash, arrows, and worm phrases.")
    ap.add_argument("paths", nargs="*", help="files or dirs to scan; diff files with --diff")
    ap.add_argument("--strict", action="store_true", help="exit 1 when findings exist")
    ap.add_argument("--diff", action="store_true", help="read unified diffs, scan added lines only")
    args = ap.parse_args(argv)
    findings = []
    if args.diff:
        diff_inputs = []
        if args.paths:
            for p in args.paths:
                with open(p, encoding="utf-8", errors="replace") as fh:
                    diff_inputs.append(fh.read())
        else:
            data = sys.stdin.read()
            diff_inputs.append(data if data else "")
        for d in diff_inputs:
            findings.extend(scan_diff_text(d))
    else:
        if args.paths:
            for p in collect_files(args.paths):
                try:
                    findings.extend(scan_file(p))
                except FileNotFoundError:
                    print("missing file: %s" % p, file=sys.stderr)
                    return 2
                except OSError as exc:
                    print("cannot read %s: %s" % (p, exc), file=sys.stderr)
                    return 2
        else:
            findings.extend(scan_text("<stdin>", sys.stdin.read()))
    for path, lineno, col, family, phrase in findings:
        print(format_finding(path, lineno, col, family, phrase))
    if findings:
        print("%d finding(s)" % len(findings))
    else:
        print("OK: no findings")
    if args.strict and findings:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

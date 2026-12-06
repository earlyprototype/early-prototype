#!/usr/bin/env python3
"""Regression checks for check_dewormer.py."""

import os
import sys
import tempfile
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import check_dewormer as dew

EM = "\u2014"
ARR = "\u2192"


def test_em_dash_found():
    found = dew.scan_text("f.md", "Text with " + EM + " here.\n")
    assert len(found) == 1, found
    path, line, col, fam, phrase = found[0]
    assert (path, line, col) == ("f.md", 1, 11), found
    assert fam == "reframe", found
    assert phrase == EM, found


def test_em_dash_skipped_in_exempt():
    cases = [
        "```\nline " + EM + " here\n```\n",
        "~~~\nline " + EM + " here\n~~~\n",
        "Use `" + EM + "` here.\n",
        "Use ``a " + EM + " b`` here.\n",
        "<!-- line " + EM + " here -->\n",
        "<!--\nline " + EM + " here\n-->\n",
        "---\ntitle: x " + EM + " y\n---\nBody clean.\n",
        "> Quoted " + EM + " here.\n",
        "   > Quoted " + EM + " here.\n",
    ]
    for text in cases:
        found = dew.scan_text("f.md", text)
        assert found == [], (text, found)


def test_arrows_found():
    for tok in ["->", "=>", ARR]:
        found = dew.scan_text("f.md", "Step " + tok + " done.\n")
        assert len(found) == 1, (tok, found)
        path, line, col, fam, phrase = found[0]
        assert fam == "prose-arrow", (tok, found)
        assert phrase == tok, (tok, found)
        assert col == 6, (tok, found)


def test_arrows_skipped_in_exempt():
    cases = [
        "```\na -> b\n```\n",
        "Use `a -> b` here.\n",
        "<!-- a -> b -->\n",
        "---\ntitle: a -> b\n---\nBody clean.\n",
        "> a -> b\n",
        "See https://example.com/a->b here.\n",
        "Use `x => y` here.\n",
        "See https://example.com/x=>y here.\n",
    ]
    for text in cases:
        found = dew.scan_text("f.md", text)
        assert found == [], (text, found)


def test_url_exempt_for_terms():
    found = dew.scan_text("f.md", "See https://example.com/actually here.\n")
    assert found == [], found


def test_nine_families():
    cases = [
        ("The culprit is here.\n", "code-speak"),
        ("The key insight is here.\n", "spotlighting"),
        ("Let me be blunt about this.\n", "candor"),
        ("Great catch on that bug.\n", "validation"),
        ("It is actually correct.\n", "adverb"),
        ("It is not just slow.\n", "reframe"),
        ("Worth noting that it fails.\n", "hedging"),
        ("Check the blast radius.\n", "metaphor"),
        ("Verdict: solid.\n", "signoff"),
    ]
    for text, fam in cases:
        found = dew.scan_text("f.md", text)
        assert len(found) == 1, (text, found)
        assert found[0][3] == fam, (text, found)


def test_more_family_terms():
    cases = [
        ("It is load-bearing.\n", "code-speak"),
        ("That failed footgun ships.\n", "code-speak"),
        ("It does the heavy lifting.\n", "code-speak"),
        ("Bottom line: it ships.\n", "spotlighting"),
        ("Why this matters is clear.\n", "spotlighting"),
        ("My honest read is short.\n", "candor"),
        ("Full stop. It ships.\n", "candor"),
        ("Exactly right on that.\n", "validation"),
        ("Spot on with that.\n", "validation"),
        ("It is genuinely fast.\n", "adverb"),
        ("If anything it ships.\n", "hedging"),
        ("To be fair it ships.\n", "hedging"),
        ("Use the happy path.\n", "metaphor"),
        ("It is a gotcha.\n", "metaphor"),
        ("Want me to add tests?\n", "signoff"),
        ("Happy to help here.\n", "signoff"),
        ("Just let me know soon.\n", "signoff"),
    ]
    for text, fam in cases:
        found = dew.scan_text("f.md", text)
        assert len(found) == 1, (text, found)
        assert found[0][3] == fam, (text, found)


def test_case_insensitive():
    found = dew.scan_text("f.md", "GREAT CATCH on that.\n")
    assert len(found) == 1 and found[0][3] == "validation", found
    found = dew.scan_text("f.md", "The Key Insight is here.\n")
    assert len(found) == 1 and found[0][3] == "spotlighting", found


def test_longest_match_wins():
    found = dew.scan_text("f.md", "That actually matters here.\n")
    assert len(found) == 1, found
    assert found[0][3] == "spotlighting", found


def test_col_numbers():
    found = dew.scan_text("f.md", "ab actually cd\n")
    assert len(found) == 1, found
    assert found[0][1] == 1 and found[0][2] == 4, found
    found = dew.scan_text("f.md", "one\ntwo actually here\n")
    assert len(found) == 1, found
    assert found[0][1] == 2 and found[0][2] == 5, found


def test_terms_skipped_in_code():
    cases = [
        "```\nactually\n```\n",
        "Use `actually` here.\n",
        "Use `Great catch` here.\n",
        "> Actually quoted.\n",
        "<!-- actually -->\n",
        "---\ntitle: actually\n---\nClean body.\n",
    ]
    for text in cases:
        found = dew.scan_text("f.md", text)
        assert found == [], (text, found)


def test_underscore_name_not_flagged():
    found = dew.scan_text("f.md", "Call sanity_check now.\n")
    assert found == [], found
    found = dew.scan_text("f.md", "Call `sanity_check` now.\n")
    assert found == [], found


def test_strict_exit_codes():
    with tempfile.TemporaryDirectory() as tmp:
        bad = Path(tmp) / "bad.md"
        good = Path(tmp) / "good.md"
        bad.write_text("It is actually here.\n", encoding="utf-8")
        good.write_text("It is here.\n", encoding="utf-8")
        buf = StringIO()
        with redirect_stdout(buf):
            code = dew.main([str(bad)])
        assert code == 0, code
        assert "actually" in buf.getvalue(), buf.getvalue()
        buf = StringIO()
        with redirect_stdout(buf):
            code = dew.main([str(bad), "--strict"])
        assert code == 1, code
        buf = StringIO()
        with redirect_stdout(buf):
            code = dew.main([str(good), "--strict"])
        assert code == 0, code
        assert "OK" in buf.getvalue(), buf.getvalue()


def test_diff_mode_added_only():
    diff = (
        "diff --git a/docs/note.md b/docs/note.md\n"
        "--- a/docs/note.md\n"
        "+++ b/docs/note.md\n"
        "@@ -1,2 +1,3 @@\n"
        " context actually here\n"
        "-removed actually here\n"
        "+added actually here\n"
        "+added clean here\n"
    )
    found = dew.scan_diff_text(diff)
    assert len(found) == 1, found
    path, line, col, fam, phrase = found[0]
    assert path == "docs/note.md", found
    assert line == 2, found
    assert col == 7, found
    assert fam == "adverb", found
    assert phrase == "actually", found


def test_diff_mode_typography():
    diff = (
        "diff --git a/x.md b/x.md\n"
        "--- a/x.md\n"
        "+++ b/x.md\n"
        "@@ -1 +1 @@\n"
        "-old clean\n"
        "+new " + EM + " here\n"
    )
    found = dew.scan_diff_text(diff)
    assert len(found) == 1 and found[0][3] == "reframe", found
    diff2 = (
        "diff --git a/x.md b/x.md\n"
        "--- a/x.md\n"
        "+++ b/x.md\n"
        "@@ -1 +1 @@\n"
        "-old clean\n"
        "+new -> here\n"
    )
    found2 = dew.scan_diff_text(diff2)
    assert len(found2) == 1 and found2[0][3] == "prose-arrow", found2


def test_diff_mode_skips_quote_and_code():
    diff = (
        "diff --git a/x.md b/x.md\n"
        "--- a/x.md\n"
        "+++ b/x.md\n"
        "@@ -1,3 +1,5 @@\n"
        " context\n"
        "+> quoted actually here\n"
        "+Use `actually` here.\n"
        "+```\n"
        "+actually\n"
    )
    found = dew.scan_diff_text(diff)
    assert found == [], found


def test_readme_passes_strict():
    root = Path(__file__).resolve().parents[1]
    readme = root / "README.md"
    found = dew.scan_file(str(readme))
    assert found == [], found
    buf = StringIO()
    with redirect_stdout(buf):
        code = dew.main([str(readme), "--strict"])
    assert code == 0, (code, buf.getvalue())


if __name__ == "__main__":
    test_em_dash_found()
    test_em_dash_skipped_in_exempt()
    test_arrows_found()
    test_arrows_skipped_in_exempt()
    test_url_exempt_for_terms()
    test_nine_families()
    test_more_family_terms()
    test_case_insensitive()
    test_longest_match_wins()
    test_col_numbers()
    test_terms_skipped_in_code()
    test_underscore_name_not_flagged()
    test_strict_exit_codes()
    test_diff_mode_added_only()
    test_diff_mode_typography()
    test_diff_mode_skips_quote_and_code()
    test_readme_passes_strict()
    print("dewormer tests OK")

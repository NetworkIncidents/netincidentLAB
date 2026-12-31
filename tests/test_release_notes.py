"""Tests for .github/release_notes.py. Run from the repo: python3 tests/test_release_notes.py"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / ".github"))
import release_notes as rn  # noqa: E402

failed = 0


def check(name, ok, got=""):
    global failed
    failed += not ok
    print(("ok    " if ok else "FAIL  ") + name + ("" if ok else f"\n      got: {got!r}"))


def refused(text, version):
    try:
        return not rn.notes(text, version)
    except SystemExit:
        return True


SAMPLE = """# Changelog

Intro.

## Unreleased

- secret plan

## 1.2.0 (2030-01-02)

- **One:** first line
  goes on, see [the guide](docs/install.md#update).
- Two, on [a site](https://example.com).

A paragraph
over two lines.

## 1.1.0 (2030-01-01)

- Older.

## 1.0.0 (2029-01-01)
"""
n = rn.notes(SAMPLE, "1.2.0")
check("versions in order, Unreleased left out", list(rn.sections(SAMPLE)) == ["1.2.0", "1.1.0", "1.0.0"], list(rn.sections(SAMPLE)))
check("a wrapped bullet becomes one line", "- **One:** first line goes on, see [the guide]" in n, n)
check("bullets stay apart", "\n- Two, on" in n, n)
check("a wrapped paragraph becomes one line", "\n\nA paragraph over two lines.\n" in n, n)
check("a repo link gets its full address", "](https://github.com/NetworkIncidents/netincidentLAB/blob/v1.2.0/docs/install.md#update)" in n, n)
check("other links stay as they are", "[a site](https://example.com)" in n, n)
check("only this version's text", "Older" not in n and "secret plan" not in n and "Intro" not in n, n)
check("starts with how to update", n.startswith("**To install or update"), n)
check("an empty section is refused", refused(SAMPLE, "1.0.0"))
check("a missing version is refused", refused(SAMPLE, "9.9.9"))
check("'Unreleased' is refused", refused(SAMPLE, "Unreleased"))

real = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
versions = list(rn.sections(real))
check("the real change notes have versions", bool(versions), versions)
check("newest first", versions == sorted(versions, key=lambda v: [int(p) for p in v.split(".")], reverse=True), versions)
headings = [l for l in real.splitlines() if l.startswith("## ")]
check("every heading is a version with a date, or Unreleased", len(headings) == len(versions) + headings.count("## Unreleased"), headings)
for v in versions:
    check(f"{v} has a release text", not refused(real, v))

print(f"\n{failed} failed" if failed else "\nall passed")
sys.exit(bool(failed))

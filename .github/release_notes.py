"""The text of a release page, taken from CHANGELOG.md.

  python3 .github/release_notes.py           the newest numbered version, e.g. 0.2.0
  python3 .github/release_notes.py 0.2.0     that version's release text

Fails if the version has no section, or an empty one.
"""
import re
import sys
from pathlib import Path

REPO = "https://github.com/NetworkIncidents/netincidentLAB"
CHANGELOG = Path(__file__).resolve().parent.parent / "CHANGELOG.md"
HEADING = re.compile(r"^## (\d+\.\d+\.\d+) \(\d{4}-\d{2}-\d{2}\)$")


def sections(text):
    """{version: [lines]} in the file's order. "Unreleased" and anything else is left out."""
    out, lines = {}, None
    for line in text.splitlines():
        if line.startswith("## "):
            m = HEADING.match(line.strip())
            lines = out.setdefault(m[1], []) if m else None
        elif lines is not None:
            lines.append(line.rstrip())
    return out


def unwrap(lines):
    """One line per paragraph or bullet: a release page shows every line break as one."""
    out = []
    for line in lines:
        new = not line or line.startswith(("#", "- "))
        if new or not out or not out[-1] or out[-1].startswith("#"):
            out.append(line.strip())
        else:
            out[-1] += " " + line.strip()
    return "\n".join(out).strip()


def notes(text, version):
    body = unwrap(sections(text).get(version, []))
    if not body:
        raise SystemExit(f"CHANGELOG.md has nothing under '## {version} (date)'")
    # links to files in the repo need their full address on a release page
    body = re.sub(r"\]\((?!https?://|#)([^)]+)\)", rf"]({REPO}/blob/v{version}/\1)", body)
    return (f"**To install or update, run the [install command]({REPO}/blob/main/docs/install.md).** "
            f"Updating keeps your labs.\n\n{body}\n")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", newline="\n")
    text = CHANGELOG.read_text(encoding="utf-8")
    if len(sys.argv) > 1:
        print(notes(text, sys.argv[1]), end="")
    else:
        newest = next(iter(sections(text)), None)
        if not newest:
            raise SystemExit("CHANGELOG.md has no '## X.Y.Z (date)' section")
        print(newest)

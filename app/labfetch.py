"""Import a lab straight from its GitHub link.

A learner pastes the link to one lab's folder, e.g.
  https://github.com/NetworkIncidents/labs/tree/main/001-ping-works-websites-dont
and gets the normal import review (labio.stage), as if they had uploaded
that folder as a .zip.

Only repositories in ALLOWED: links are a convenience for Network Incidents'
own labs, not a way to pull arbitrary code from the internet (an uploaded
file still can be, after the review). GitHub has no "download one folder",
so this downloads the repository's zip (codeload.github.com, size-capped)
and keeps only that folder.
"""
from __future__ import annotations

import io
import re
import urllib.error
import urllib.request
import zipfile

from . import labio

ALLOWED = {("networkincidents", "labs")}   # (owner, repo), lowercase
REFS = ("main",)                            # branches a link may name (never a commit id)
MAX_REPO_ZIP = 30 * 1024 * 1024
SAFE = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
LINK = re.compile(r"^https://github\.com/([^/]+)/([^/]+)/(?:tree|blob)/([^/]+)/([^/?#]+)(?:[/?#].*)?$")


def parse(url: str) -> tuple[str, str, str, str]:
    """(owner, repo, ref, folder) from a lab folder link, or a LabIOError that says what's wrong."""
    m = LINK.match((url or "").strip())
    if not m:
        raise labio.LabIOError("paste the link to one lab's folder on GitHub, like "
                               "https://github.com/NetworkIncidents/labs/tree/main/001-ping-works-websites-dont")
    owner, repo, ref, folder = m.groups()
    if (owner.lower(), repo.lower()) not in ALLOWED:
        raise labio.LabIOError("links only work for Network Incidents' labs (github.com/NetworkIncidents/labs). "
                               "For other labs, download them and use Import with the file.")
    if not SAFE.match(folder) or folder in (".", ".."):
        raise labio.LabIOError("that link doesn't point at a lab folder")
    # Only the published version. GitHub serves a fork's commits through the
    # original repository's address too, so a commit id in the link could be
    # anyone's code wearing this repository's name.
    if ref not in REFS:
        raise labio.LabIOError(f"links must point at the published labs (…/tree/{REFS[0]}/…), "
                               "not at another version or commit")
    return owner, repo, ref, folder


def _download(owner: str, repo: str, ref: str) -> bytes:
    url = f"https://codeload.github.com/{owner}/{repo}/zip/{ref}"
    req = urllib.request.Request(url, headers={"User-Agent": "netincidentlab"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            data = r.read(MAX_REPO_ZIP + 1)
    except urllib.error.HTTPError as e:
        raise labio.LabIOError("GitHub doesn't have that (is the link right?)" if e.code == 404
                               else f"GitHub answered {e.code}; try again in a minute")
    except (urllib.error.URLError, TimeoutError, OSError):
        raise labio.LabIOError("couldn't reach GitHub. Is this PC online?")
    if len(data) > MAX_REPO_ZIP:
        raise labio.LabIOError("that repository is too big to fetch")
    return data


def folder_zip(repo_zip: bytes, folder: str) -> bytes:
    """Only `folder` (from the repo zip's single top folder), as its own zip `folder/…`."""
    try:
        z = zipfile.ZipFile(io.BytesIO(repo_zip))
    except zipfile.BadZipFile:
        raise labio.LabIOError("GitHub sent something that isn't a zip")
    out = io.BytesIO()
    n = 0
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as w:
        for i in z.infolist():
            parts = i.filename.split("/")
            if len(parts) < 3 or parts[1] != folder or i.is_dir():
                continue
            n += 1
            if n > labio.MAX_FILES:
                raise labio.LabIOError(f"too many files (max {labio.MAX_FILES})")
            info = zipfile.ZipInfo("/".join(parts[1:]), i.date_time)
            info.external_attr = i.external_attr   # keeps the executable bit, and marks links (labio refuses them)
            info.compress_type = zipfile.ZIP_DEFLATED
            w.writestr(info, z.read(i))
    if not n:
        raise labio.LabIOError(f"there's no lab folder called {folder} there")
    return out.getvalue()


def stage_from_link(url: str) -> dict:
    owner, repo, ref, folder = parse(url)
    data = folder_zip(_download(owner, repo, ref), folder)
    preview = labio.stage(data, f"{folder}.zip")
    preview["source"] = f"github.com/{owner}/{repo}/{folder}"
    return preview

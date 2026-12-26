"""When a deploy, an incident or another job fails: what happened, in plain words, and
what to do next. The job log keeps the technical text; this reads it and returns

  {"title": one line, "fix": [what to try, in order]}

The UI shows that (web/app.js, renderTrouble), so a learner never has to make sense of
Docker's or containerlab's own errors. It only explains why a *lab* didn't start: it
never looks at devices, so it can't give an incident's fault away."""
from __future__ import annotations

import re

ISSUES = "https://github.com/NetworkIncidents/netincidentLAB/issues"
_ACTIONS = {"deploy": "This lab didn't start", "destroy": "This lab didn't stop cleanly",
            "reconnect": "Some cables couldn't be reconnected", "incident": "This incident couldn't start"}


def _host(m: re.Match) -> str:
    return next((g for g in m.groups() if g), "the download server")


# (pattern, what happened, what to do). The first match wins, so the specific ones come first.
# {0} is the pattern's first filled group.
_RULES: list[tuple[str, str, list[str]]] = [
    (r"no space left on device",
     "Docker has run out of disk space",
     ["Free some space on this computer, then deploy again.",
      "Docker keeps old downloads: `docker image prune -a` removes the ones nothing uses (a lab downloads its own again when it needs them)."]),
    (r"toomanyrequests|rate limit",
     "The download server says there were too many downloads from your network",
     ["Wait an hour, then deploy again.", "On a shared network (school, office), try another connection."]),
    (r"(?:lookup ([\w.-]+)[^\n]*(?:no such host|server misbehaving|i/o timeout|try again))|"
     r"(?:https://([\w.-]+)[^\n]*(?:i/o timeout|connection refused|connection reset|network is unreachable|"
     r"no route to host|TLS handshake timeout|deadline exceeded|Client\.Timeout|unexpected EOF))|"
     r"(?:fetching https://([\w.-]+)[^\n]*(?:temporary error|network error|DNS))",
     "Couldn't download part of this lab from {0}",
     ["Check that this computer is online, then deploy again. What's already downloaded is kept.",
      "On a work or school network, {0} may be blocked: try another network, or ask them to allow it."]),
    (r"x509: |certificate signed by unknown authority|certificate has expired",
     "The download was refused because its security certificate didn't check out",
     ["Check this computer's date and time.",
      "Work and school networks often inspect traffic, which breaks downloads: try another network."]),
    (r"no matching manifest for ([\w/]+)|exec format error",
     "One of this lab's devices isn't made for this computer's processor",
     ["Look at the job log for the image's name: it needs a version for your processor (ARM or Intel/AMD)."]),
    (r"(?:pull access denied for|repository) ([\w./:-]+)[^\n]*(?:does not exist|denied|not found)|"
     r"manifest for ([\w./:-]+) not found|manifest unknown|(?:unauthorized|denied): ",
     "One of this lab's images can't be downloaded",
     ["Its name may be misspelled in the lab's files, or it's private.",
      "Vendor images (such as cEOS) aren't free to download: you add them to Docker yourself."]),
    (r"annot connect to the Docker daemon|dial unix[^\n]*docker\.sock|error during connect",
     "Docker isn't answering",
     ["Check that Docker (Docker Desktop on Windows and Mac) is running, then try again."]),
    (r"annot allocate memory|out of memory|OOM ?[Kk]ill|exit(?:ed with)? code:? 137",
     "Docker ran out of memory",
     ["Destroy the labs you aren't using, then deploy again.",
      "Docker Desktop: Settings > Resources sets how much memory Docker may use."]),
    (r"(?:container name|name) \"?/?([\w.-]+)\"? is already in use|containers? \[?[^\n]*already exist",
     "Devices with the same names are already running",
     ["Another lab with the same name is running. Destroy that one first, then deploy again."]),
    (r"(?:yaml: |YAML)[^\n]*?line (\d+)",
     "This lab's topology file has a mistake near line {0}",
     ["Fix that line in the lab's .clab.yml file, or import the lab again."]),
    (r"bind[^\n]*(?:doesn't exist|does not exist|no such file)|"
     r"(?:failed to verify bind path|bind source path)[^\n]*|stat [^\n]*: no such file or directory",
     "A file this lab needs is missing",
     ["Import the lab again. If it's one of the app's own labs, run the install command again."]),
    (r"lab never became healthy",
     "The lab started, but its network never settled",
     ["Start it again: a slow or busy computer sometimes needs a second try.",
      "Destroy other running labs first, to give this one more room."]),
    (r"the fault never took effect|fault injection failed on (\S+)",
     "The lab is fine, but breaking it on purpose didn't work",
     ["Start the incident again.", "If it happens twice, it's our bug, not yours: please report it."]),
]
_COMPILED = [(re.compile(p, re.I), t, f) for p, t, f in _RULES]


def explain(action: str, log: str) -> dict:
    """What to tell the learner about a failed job, from the end of its log."""
    lead = _ACTIONS.get(action, "That didn't work")
    tail = log[-20_000:]
    for pat, title, fix in _COMPILED:
        if m := pat.search(tail):
            who = _host(m)
            return {"title": f"{lead}. {title.replace('{0}', who)}.", "fix": [f.replace("{0}", who) for f in fix]}
    return {"title": f"{lead}.",
            "fix": ["Try once more: a busy computer is the usual reason.",
                    f"If it fails again, copy the details and report it: {ISSUES}"]}

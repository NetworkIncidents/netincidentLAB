"""Beginner tips for vtysh: turns FRR's terse errors into advice.

Pure logic, no terminal I/O, so it can be tested on its own. The command
grammar comes from `vtysh --dryrun -c "find ."`, saved at image build time:
one line per command form, "  (node)  template", e.g.
  (view)  show ip ospf [vrf <NAME|all>] neighbor [json]

Template syntax (FRR's): lowercase words are keywords, UPPERCASE / A.B.C.D /
(1-100) are values, [x] is optional, <a|b> is "one of", {a|b} is "any of, in
any order", WORD... takes the rest of the line.
"""
from __future__ import annotations

import os
import re
from functools import lru_cache

GRAMMAR_FILE = os.environ.get("NETINCIDENTLAB_GRAMMAR", "/usr/local/share/netincidentlab/commands.txt")

EXEC_NODES = ("view", "enable")
ROUTER_NODES = ("ospf", "ospf6", "bgp", "rip", "ripng", "isis", "openfabric",
                "eigrp", "babel", "ldp")

# How to get into a configuration node, for "that command goes under …" tips.
NODE_ENTRY = {
    "config": None,
    "interface": "interface <name>",
    "ospf": "router ospf",
    "ospf6": "router ospf6",
    "bgp": "router bgp <your AS number>",
    "rip": "router rip",
    "routemap": "route-map <NAME> permit 10",
}
NODE_LABEL = {
    "config": "configuration mode",
    "interface": "an interface",
    "ospf": "OSPF (router ospf)",
    "ospf6": "OSPFv3 (router ospf6)",
    "bgp": "BGP (router bgp)",
    "rip": "RIP (router rip)",
    "routemap": "a route-map",
}


# --- grammar -----------------------------------------------------------------

_TOK = re.compile(r"[\[\]<>{}()|]|[^\s\[\]<>{}()|]+")
_KEYWORD = re.compile(r"[a-z0-9][a-z0-9_.:+-]*")
_RANGE = re.compile(r"(-?\d+)-(\d+)")


class _Parser:
    def __init__(self, text: str):
        self.toks = _TOK.findall(text)
        self.pos = 0

    def seq(self, stop: set[str]) -> list:
        out = []
        while self.pos < len(self.toks) and self.toks[self.pos] not in stop:
            out.append(self.elem())
        return out

    def options(self, close: str) -> list[list]:
        opts = [self.seq({"|", close})]
        while self.pos < len(self.toks) and self.toks[self.pos] == "|":
            self.pos += 1
            opts.append(self.seq({"|", close}))
        if self.pos >= len(self.toks) or self.toks[self.pos] != close:
            raise ValueError("unbalanced")
        self.pos += 1
        return opts

    def elem(self):
        t = self.toks[self.pos]
        self.pos += 1
        if t == "[":
            return ("opt", self.options("]"))
        if t == "<":
            return ("alt", self.options(">"))
        if t == "{":
            return ("set", self.options("}"))
        if t == "(":
            opts = self.options(")")
            if len(opts) == 1 and len(opts[0]) == 1 and opts[0][0][0] in ("kw", "var") \
                    and _RANGE.fullmatch(opts[0][0][1]):
                return ("var", "(" + opts[0][0][1] + ")")
            return ("alt", opts)
        if t in ")]>}|":
            raise ValueError("unexpected " + t)
        t = t.split("$", 1)[0]
        if _KEYWORD.fullmatch(t) and re.search("[a-z]", t):
            return ("kw", t)
        return ("var", t)


def parse(template: str) -> list | None:
    try:
        p = _Parser(template)
        seq = p.seq(set())
        return seq if p.pos == len(p.toks) else None
    except (ValueError, IndexError):
        return None


@lru_cache(maxsize=1)
def grammar() -> dict[str, list[tuple[str, list]]]:
    """node -> [(template, parsed)]"""
    out: dict[str, list[tuple[str, list]]] = {}
    seen = set()
    try:
        lines = open(GRAMMAR_FILE, encoding="utf-8", errors="replace").read().splitlines()
    except OSError:
        return out
    for line in lines:
        m = re.match(r"\s*\((.+?)\)\s+(.*\S)", line)
        if not m or (m[1], m[2]) in seen:
            continue
        seen.add((m[1], m[2]))
        seq = parse(m[2])
        if seq is not None:
            out.setdefault(m[1], []).append((m[2], seq))
    return out


# --- matching ----------------------------------------------------------------

def _dl(a: str, b: str) -> int:
    """Damerau-Levenshtein distance (adjacent swaps count as one edit)."""
    d = [[0] * (len(b) + 1) for _ in range(len(a) + 1)]
    for i in range(len(a) + 1):
        d[i][0] = i
    for j in range(len(b) + 1):
        d[0][j] = j
    for i in range(1, len(a) + 1):
        for j in range(1, len(b) + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            d[i][j] = min(d[i - 1][j] + 1, d[i][j - 1] + 1, d[i - 1][j - 1] + cost)
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                d[i][j] = min(d[i][j], d[i - 2][j - 2] + 1)
    return d[len(a)][len(b)]


def kw_cost(u: str, kw: str) -> float | None:
    """0 for the keyword, almost 0 for an abbreviation of it (so an exact word
    wins: `ip` means ip, not ipv6), a bigger cost for a typo."""
    u = u.lower()
    if u == kw:
        return 0.0
    if kw.startswith(u):
        return ABBREV
    if len(u) < 3:
        return None
    d = _dl(u, kw)
    if len(u) < len(kw):  # a misspelled abbreviation, e.g. "nieg" for "neighbor"
        d = min(d, _dl(u, kw[:len(u)]))
    if d > (1 if len(kw) <= 4 else 2):
        return None
    return 0.8 * d


ABBREV = 0.05
VALID = 0.5  # below this, every word was right (exact, abbreviated or a value)

_IPV4 = r"\d{1,3}(?:\.\d{1,3}){3}"


def var_cost(kind: str, u: str) -> float | None:
    r = _RANGE.fullmatch(kind.strip("()"))
    if r:
        return 0.0 if u.lstrip("-").isdigit() and int(r[1]) <= int(u) <= int(r[2]) else None
    if kind == "A.B.C.D":
        return 0.0 if re.fullmatch(_IPV4, u) else None
    if kind == "A.B.C.D/M":
        return 0.0 if re.fullmatch(_IPV4 + r"/\d{1,2}", u) else None
    if kind.startswith("X:X::X:X"):
        return 0.0 if ":" in u and ("/" in u) == kind.endswith("/M") else None
    # A free-form value (a name, interface, …). Plain lowercase words are more
    # likely a mistyped keyword, so make those a poor fit.
    return 2.0 if u.isalpha() and u.islower() else 0.2


def _walk(stack, utoks, i, cost, words, limit, partial, out):
    """Depth-first match of utoks[i:] against the frames on `stack`.

    stack: tuple of (seq, index) frames, innermost first.
    out:   list of (cost, words, next_stack) — next_stack is None for a
           complete match, or the remaining frames for a partial one."""
    if cost > limit or len(out) > 40:
        return
    while stack and stack[0][1] >= len(stack[0][0]):
        stack = stack[1:]
    n = len(utoks)
    if not stack:
        if i == n:
            out.append((cost, words, None))
        return
    if i == n and partial:
        out.append((cost, words, stack))
        return
    seq, k = stack[0]
    rest = ((seq, k + 1),) + stack[1:]
    kind, val = seq[k]
    if kind == "kw":
        if i < n:
            c = kw_cost(utoks[i], val)
            if c is not None:
                _walk(rest, utoks, i + 1, cost + c, words + (val,), limit, partial, out)
    elif kind == "var":
        if i < n:
            if val.endswith("..."):
                _walk(rest, utoks, n, cost + 0.2, words + tuple(utoks[i:]), limit, partial, out)
            else:
                c = var_cost(val, utoks[i])
                if c is not None:
                    _walk(rest, utoks, i + 1, cost + c, words + (utoks[i],), limit, partial, out)
    elif kind in ("opt", "alt"):
        if kind == "opt":
            _walk(rest, utoks, i, cost, words, limit, partial, out)
        for opt in val:
            if opt and i < n:
                _walk(((opt, 0),) + rest, utoks, i, cost, words, limit, partial, out)
            elif not opt:
                _walk(rest, utoks, i, cost, words, limit, partial, out)
    elif kind == "set":
        _walk(rest, utoks, i, cost, words, limit, partial, out)
        for j, opt in enumerate(val):
            if opt and i < n:
                remaining = val[:j] + val[j + 1:]
                again = (([("set", remaining)], 0),) if remaining else ()
                _walk(((opt, 0),) + again + rest, utoks, i, cost, words, limit, partial, out)


def match(seq: list, utoks: list[str], limit: float = 3.0, partial: bool = False):
    out: list = []
    _walk(((seq, 0),), utoks, 0, 0.0, (), limit, partial, out)
    return out


def _first(stack) -> tuple[set[str], bool]:
    """What can be typed next at this point: ({words/values}, can_end_here)."""
    acc: set[str] = set()
    for seq, k in stack:
        s, nullable = _first_seq(seq[k:])
        acc |= s
        if not nullable:
            return acc, False
    return acc, True


def _first_seq(seq) -> tuple[set[str], bool]:
    acc: set[str] = set()
    for kind, val in seq:
        if kind in ("kw", "var"):
            acc.add(val)
            return acc, False
        nullable = kind in ("opt", "set")
        for opt in val:
            s, n = _first_seq(opt)
            acc |= s
            nullable = nullable or n
        if not nullable:
            return acc, False
    return acc, True


def nodes_for(mode: str | None) -> tuple[str, ...]:
    """Grammar nodes reachable at a prompt mode ("config-if", None = exec)."""
    if mode is None:
        return EXEC_NODES
    if mode == "config":
        return ("config",)
    if mode == "config-if":
        return ("interface", "config")
    if mode == "config-router":
        return ROUTER_NODES + ("config",)
    if mode.startswith("config-router-af"):
        return tuple(n for n in grammar() if n.startswith("bgp ")) + ("bgp", "config")
    if mode == "config-route-map":
        return ("routemap", "config")
    return ("config",)


def best(nodes, utoks, limit=3.0):
    """Lowest-cost complete matches across these nodes: [(cost, command, node, template)]."""
    g = grammar()
    found: dict[str, tuple] = {}
    for node in nodes:
        for template, seq in g.get(node, ()):
            if seq and seq[0][0] == "var":
                continue  # a bare value as the whole command would match any word
            for cost, words, _ in match(seq, utoks, limit):
                cmd = " ".join(words)
                if cmd not in found or cost < found[cmd][0]:
                    found[cmd] = (cost, cmd, node, template)
    ranked = sorted(found.values(), key=lambda r: (r[0], len(r[1])))
    if not ranked:
        return []
    top = ranked[0][0]
    return [r for r in ranked if r[0] <= top + 0.01][:3]


def next_words(nodes, utoks) -> tuple[list[str], bool]:
    """Words that can follow utoks exactly as typed, and whether utoks is
    already a complete command."""
    g = grammar()
    nxt: set[str] = set()
    complete = False
    for node in nodes:
        for _, seq in g.get(node, ()):
            for cost, _, stack in match(seq, utoks, VALID, partial=True):
                if stack is None:
                    complete = True
                else:
                    s, can_end = _first(stack)
                    nxt |= s
                    complete = complete or can_end
    # Words from the commands beginners use most come first.
    import notes
    common = {w for n in notes.NOTES for w in n["cmd"].split()}
    kws = sorted((w for w in nxt if _KEYWORD.fullmatch(w)), key=lambda w: (w not in common, w))
    vals = sorted(w for w in nxt if not _KEYWORD.fullmatch(w))
    return kws + vals, complete


# --- advice ------------------------------------------------------------------

def _q(cmd: str) -> str:
    return f"`{cmd}`"


def _list(words: list[str], n: int = 10) -> str:
    shown = ", ".join(words[:n])
    return shown + (", …" if len(words) > n else "")


def _is_exec(mode):
    return mode is None


def _where(node: str, mode: str | None) -> str:
    """How to reach `node` from the current prompt mode."""
    entry = NODE_ENTRY.get(node)
    label = NODE_LABEL.get(node, f"the {node} section")
    if node == "config":
        return "That's a configuration command. Type `configure terminal` (or `conf t`) first."
    steps = ["`configure terminal`"] if _is_exec(mode) else []
    if entry:
        steps.append(_q(entry))
    how = ", then ".join(steps) if steps else ""
    example = " (for example `interface eth1`)" if node == "interface" else ""
    return f"That command goes under {label}." + (f" Get there with {how}{example}." if how else "")


def unknown(cmd: str, mode: str | None) -> list[str]:
    utoks = cmd.split()
    if not utoks:
        return []
    if utoks[0] == "explain":
        return explain(utoks[1:], mode)
    if utoks[0] == "help":
        return help_topic(utoks[1:], mode)

    here = nodes_for(mode)
    cur = best(here, utoks)
    others = [n for n in grammar() if n not in here]
    # `do <cmd>` runs exec commands from config mode.
    if not _is_exec(mode) and utoks[0] == "do" and len(utoks) > 1:
        ex = best(EXEC_NODES, utoks[1:])
        if ex and ex[0][0] >= VALID:
            return ["Did you mean: " + _q("do " + ex[0][1]) + " ?"]
        cur = cur or ex
    other = best(others, utoks)

    if other and other[0][0] <= 1.7 and (not cur or other[0][0] + 0.5 < cur[0][0]):
        cost, fixed, node, _ = other[0]
        if node in EXEC_NODES:
            lines = ["`show` and other main-prompt commands don't run in configuration mode.",
                     "Put `do` in front to run it from here: " + _q("do " + fixed)]
        else:
            lines = [_where(node, mode)]
            if cost >= VALID:
                lines.append("(and check the spelling: " + _q(fixed) + ")")
        return lines

    if cur:
        cost = cur[0][0]
        if cost < VALID:
            return [f"FRR knows {_q(cur[0][1])}, but this router can't run it right now.",
                    "The protocol it belongs to may be switched off in this lab."]
        fixes = [_q(r[1]) for r in cur]
        return ["Did you mean: " + " or ".join(fixes) + " ?"]

    # No close match: find where the command stops making sense.
    for k in range(len(utoks) - 1, 0, -1):
        words, _ = next_words(here, utoks[:k])
        if words:
            prefix = " ".join(utoks[:k])
            return [f"{_q(prefix)} is fine, but {_q(utoks[k])} can't come next.",
                    f"It can be followed by: {_list(words)}",
                    f"Type {_q(prefix + ' ?')} to see each option with a description."]
    return [f"{_q(utoks[0])} isn't a command at this prompt.",
            "Type `?` to list what you can type here, or `help <topic>` to search "
            "(for example: help neighbors)."]


def incomplete(cmd: str, mode: str | None) -> list[str]:
    utoks = cmd.split()
    words, _ = next_words(nodes_for(mode), utoks)
    lines = [f"{_q(cmd)} needs more words."]
    if words:
        lines.append(f"Next can be: {_list(words)}")
    lines.append(f"Type {_q(cmd + ' ?')} to see each option with a description.")
    return lines


def ambiguous(cmd: str, mode: str | None) -> list[str]:
    return ["One of your shortened words matches more than one command word.",
            "Type a few more letters, or press Tab to finish the word for you."]


def write_failed() -> list[str]:
    return ["Saving is switched off in this lab, so that error is expected.",
            "Your changes are already active and stay until the lab is redeployed."]


# --- explain / help ------------------------------------------------------------

def _note_for(utoks: list[str]):
    """Best note for a typed command (abbreviations and small typos allowed)."""
    import notes  # notes imports this module for parse()
    best_note, best_key = None, None
    for k in range(len(utoks), 0, -1):  # longest matching prefix wins
        for note in notes.NOTES:
            for cost, _, _ in match(note["seq"], utoks[:k], 1.6):
                key = (cost, -len(note["cmd"]))
                if best_key is None or key < best_key:
                    best_note, best_key = note, key
        if best_note:
            return best_note
    return None


def _mode_hint(note) -> str:
    node = note["node"]
    if node in EXEC_NODES:
        return "main prompt; in configuration mode put `do` in front"
    if node == "any":
        return "any mode"
    entry = NODE_ENTRY.get(node)
    return "configuration mode" if node == "config" else \
        f"goes under {_q(entry)}" if entry else f"goes under {NODE_LABEL.get(node, node)}"


def explain(args: list[str], mode: str | None) -> list[str]:
    if not args:
        return ["Usage: explain <command>      for example: explain show ip route"]
    negate = args[0] == "no" and len(args) > 1
    utoks = args[1:] if negate else args
    note = _note_for(utoks)
    if note:
        lines = [f"{_q(note['cmd'])}   ({_mode_hint(note)})", note["what"]]
        if negate:
            lines.insert(1, "`no` in front undoes this setting (puts it back to the default).")
        if note.get("look"):
            lines.append("What to look for: " + note["look"])
        return lines
    found = best(tuple(grammar()), utoks, limit=1.6)
    if found:
        return [f"No beginner notes for this one yet. FRR knows it as: {found[0][3]}",
                f"Type {_q(' '.join(args) + ' ?')} for FRR's own short help."]
    return [f"I don't recognise {_q(' '.join(args))}. Try `help <topic>`, "
            "for example: help routes"]


def _stem(w: str) -> str:
    w = w.lower().replace("neighbour", "neighbor")
    return w[:-1] if len(w) > 3 and w.endswith("s") else w


def help_topic(args: list[str], mode: str | None) -> list[str]:
    import notes
    if not args:
        return []
    words = [_stem(w) for w in args if len(w) > 1]
    scored = []
    for order, note in enumerate(notes.NOTES):
        vocab = {_stem(w) for w in (note["cmd"] + " " + note["tags"]).replace("-", " ").split()}
        score = 0
        for w in words:
            if w in vocab:
                score += 2
            elif any(v.startswith(w) or (len(w) > 4 and _dl(w, v) <= 1) for v in vocab):
                score += 1
        if score:
            here = note["node"] in nodes_for(mode) or note["node"] == "any"
            scored.append((-score, not here, order, note))  # ties: notes are ordered by usefulness
    scored.sort(key=lambda s: s[:3])
    if scored:
        width = max(len(s[3]["cmd"]) for s in scored[:6])
        lines = [f"{s[3]['cmd']:<{width}}   {s[3]['what'].split('. ')[0].rstrip('.')}"
                 for s in scored[:6]]
        return lines + ["Type `explain <command>` to learn more about one of these."]
    hits = [(node, t) for node, ts in grammar().items() for t, _ in ts
            if all(w in t for w in args)]
    if hits:
        return [f"({node}) {t}" for node, t in hits[:8]] + \
               [f"{len(hits)} matches in all. Narrow it with more words."
                if len(hits) > 8 else "Type `<command> ?` for FRR's own help on one."]
    return [f"Nothing found for {_q(' '.join(args))}. Try a simpler word, like "
            "routes, neighbors, interface or ospf."]

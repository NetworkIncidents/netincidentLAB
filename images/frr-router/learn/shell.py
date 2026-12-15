"""netincidentlab learning shell: real vtysh, with beginner tips.

Runs the real /usr/bin/vtysh in a pseudo-terminal and passes every keystroke
straight through, so Tab, ?, history, Ctrl-C and everything else behave
exactly like FRR. It only watches vtysh's output: under each
"% Unknown command / Command incomplete / Ambiguous command" line it adds a
tip, and it answers two extra commands, `explain <command>` and
`help <topic>` (vtysh rejects those as unknown, and we reply instead).

Cisco habits (ios.py): a line the shell knows exactly (typed without editing
keys, or pasted) is rewritten to FRR's form before vtysh sees it (a dotted
mask, a wildcard `network`, `router ospf 1`), IOS-only show commands get an
IOS-style answer, and IOS commands this router doesn't have get a tip on
what's different. `ping` sends 5 packets, like IOS (ios-bin/ping).

Started by /usr/local/bin/vtysh for interactive sessions only. Scripts,
`vtysh -c …` and incident checks get plain vtysh.
"""
from __future__ import annotations

import codecs
import errno
import fcntl
import os
import pty
import re
import select
import subprocess
import signal
import sys
import termios
import tty

import advisor
import diagnose
import ios

REAL_VTYSH = "/usr/bin/vtysh"
IOS_BIN = "/usr/local/lib/netincidentlab/ios-bin"

TIP = "\x1b[36m"
BOLD, UNBOLD = "\x1b[1;97m", "\x1b[22;36m"
OFF = "\x1b[0m"
CODE = re.compile(r"`([^`]+)`")
BANNER = (
    f"{TIP}Learning mode: typos get suggestions · {BOLD}help <topic>{UNBOLD} finds commands · "
    f"{BOLD}explain <command>{UNBOLD} explains one.\r\n"
    f"Type {BOLD}?{UNBOLD} to list what you can type, {BOLD}Tab{UNBOLD} to complete. "
    f"Cisco habits work too. Underneath, this is real FRR.{OFF}\r\n"
)

ERROR = re.compile(r"^% (Unknown command|Command incomplete|Ambiguous command): (.*?)\s*$")
OTHER_ERROR = re.compile(r"^(% |\S+d is not running)")
# FRR refusals that surprise people coming from Cisco
FRR_DIFFERENCES = [
    (re.compile(r"Please remove all ip ospf area"),
     "FRR doesn't mix the two ways of putting interfaces in OSPF (Cisco does): use either "
     "`network … area` under `router ospf`, or `ip ospf area` on the interfaces."),
    (re.compile(r"Please remove all network commands first"),
     "FRR doesn't mix the two ways of putting interfaces in OSPF (Cisco does): use either "
     "`network … area` under `router ospf`, or `ip ospf area` on the interfaces."),
]
WRITE_FAILED = re.compile(r"Configuration write failed|Can't open configuration file|"
                          r"Error writing configuration")
PROMPT = re.compile(r"([A-Za-z0-9._-]+)(?:\(([a-z0-9-]+)\))?# ")
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b[()][A-Z0-9]")
OURS = ("explain", "help")


def _plain(s: str) -> str:
    """What the line looks like on screen: no colours, last redraw, backspaces applied."""
    s = ANSI.sub("", s)
    s = s.rstrip("\r").rsplit("\r", 1)[-1]  # a redraw starts over after \r
    out: list[str] = []
    for ch in s:
        if ch == "\b":
            if out:
                out.pop()
        else:
            out.append(ch)
    return "".join(out)


# Only these commands get live checks afterwards (keeps every other command instant).
LIVE = ("show ip ospf neighbor", "show ip ospf interface", "show interface", "show ip route", "ping")


class Filter:
    """Watches vtysh output and adds tips. Feed it text, get text back."""

    def __init__(self):
        self.buf = ""          # incomplete line held back (starts with '%')
        self.mode = None       # prompt mode the last command was typed in
        self.banner_done = False
        self.cur = ""          # current screen line, already passed on
        self.pending = None    # command (full words) waiting for its live checks
        self.output: list[str] = []
        # Cisco-habit notes: (the line as sent to vtysh, tips). Shown at the prompt
        # after that line's echo, so pasted lines each get theirs in the right place.
        self.notes: list[tuple[str, list[str]]] = []
        self.ready: list[str] = []
        self.last_cmd = None   # the last command typed, for tips under errors that don't repeat it

    def note(self, sent: str, tips: list[str]) -> None:
        self.notes = (self.notes + [(sent.strip(), tips)])[-20:]

    def _track_prompt(self, text: str) -> bool:
        found = list(PROMPT.finditer(_plain(text)))
        if found:
            self.mode = found[-1][2]
        return bool(found)

    def _command_line(self, line: str) -> bool:
        """An echoed `r1# <command>` line: remember the command for live checks."""
        plain = _plain(line)
        found = list(PROMPT.finditer(plain))
        if not found or found[0].start() != 0:
            return False
        self.mode = found[-1][2]
        self.last_cmd = plain[found[-1].end():].strip() or None
        for i, (sent, tips) in enumerate(self.notes):
            if sent == (self.last_cmd or ""):
                self.ready, self.notes = tips, self.notes[i + 1:]
                break
        self.pending, self.output = self._canonical(plain[found[-1].end():]), []
        return True

    def _canonical(self, text: str):
        toks = text.split()
        if self.mode is not None:  # config mode: only `do <exec command>`
            if not toks or toks[0] != "do":
                return None
            toks = toks[1:]
        if not toks:
            return None
        try:
            found = advisor.best(advisor.EXEC_NODES, toks, limit=advisor.VALID)
        except Exception:
            return None
        if found and found[0][0] < advisor.VALID:
            words = found[0][1].split()
            if " ".join(words).startswith(LIVE):
                return words
        return None

    def _live_tips(self) -> str:
        words, output = self.pending, "\n".join(self.output)
        self.pending, self.output = None, []
        if not words:
            return ""
        try:
            return self._tips(diagnose.after(words, output))
        except Exception as e:
            return self._tips([f"(live check unavailable: {e.__class__.__name__})"])

    def _tips(self, lines: list[str], ours: bool = False) -> str:
        if not lines:
            return ""
        out = []
        for i, line in enumerate(lines):
            lead = "  " if ours else ("  ↳ " if i == 0 else "    ")
            line = CODE.sub(BOLD + r"\1" + UNBOLD, line)  # `cmd` -> bold cmd
            out.append(f"{TIP}{lead}{line}{OFF}\r\n")
        return "".join(out)

    def _line(self, line: str, full: str) -> str:
        """A line just ended. `line` is the part not yet passed on, `full` the
        whole screen line (prompt and echo were passed on as they arrived)."""
        plain = _plain(full)
        m = ERROR.match(plain)
        if m:
            self.pending = None  # the command didn't run
            kind, cmd = m[1], m[2]
            self.last_cmd = None
            try:
                if kind == "Unknown command":
                    if cmd.split() and cmd.split()[0] in OURS and \
                            (cmd.split()[0] != "help" or len(cmd.split()) > 1):
                        return self._tips(advisor.unknown(cmd, self.mode), ours=True)
                    ans = ios.answer(cmd, self.mode)
                    if ans is not None:  # an IOS show command: our answer instead of the error
                        rows, note = ans
                        return "".join(r + "\r\n" for r in rows) + self._tips([note] if note else [], ours=True)
                    tips = ios.tip(cmd) or advisor.unknown(cmd, self.mode)
                elif kind == "Command incomplete":
                    tips = advisor.incomplete(cmd, self.mode)
                else:
                    tips = advisor.ambiguous(cmd, self.mode)
            except Exception as e:  # a tip must never break the console
                tips = [f"(learning tip unavailable: {e.__class__.__name__})"]
            return line + "\n" + self._tips(tips)
        if WRITE_FAILED.search(plain):
            return line + "\n" + self._tips(advisor.write_failed())
        for pattern, text in FRR_DIFFERENCES:
            if pattern.search(plain):
                return line + "\n" + self._tips([text])
        if self.last_cmd and OTHER_ERROR.match(plain):
            # e.g. `router ospf 1` -> "% OSPF is not running in instance mode"
            try:
                tips = ios.tip(self.last_cmd)
            except Exception:
                tips = None
            if tips:
                self.last_cmd = None
                return line + "\n" + self._tips(tips)
        pre = ""
        if self.ready and full == line and PROMPT.match(plain):
            # A whole `prompt command` line in one go (pasted lines arrive like
            # this): its prompt means the previous command is done, so its note goes first.
            pre, self.ready = self._tips(self.ready), []
        if not self._command_line(full) and self.pending and len(self.output) < 500:
            self.output.append(plain)
        return pre + line + "\n"

    def feed(self, text: str) -> str:
        out = []
        self.buf += text
        while "\n" in self.buf:
            line, self.buf = self.buf.split("\n", 1)
            full, self.cur = self.cur + line, ""
            out.append(self._line(line, full))
        out.append(self.flush(force=False))
        return "".join(out)

    def flush(self, force: bool = True) -> str:
        """Pass on the incomplete line (prompt, echo) unless it may be the start
        of an error line we still need to see whole."""
        if not self.buf or (not force and _plain(self.buf).lstrip().startswith("%")):
            return ""
        text, self.buf = self.buf, ""
        self.cur += text
        if self._track_prompt(text):
            if not self.banner_done:
                self.banner_done = True
                return BANNER + text
            notes, self.ready = self._tips(self.ready), []
            if self.pending:  # the command finished: its prompt is back
                return notes + self._live_tips() + text
            return notes + text
        return text


def _write_all(fd: int, data: bytes) -> None:
    while data:
        try:
            n = os.write(fd, data)
        except OSError as e:
            if e.errno == errno.EINTR:
                continue
            raise
        data = data[n:]


KILL_LINE = "\x15"  # Ctrl-U: vtysh clears the line being typed


class Typed:
    """Follows what's being typed, to rewrite Cisco-style lines on Enter.

    Only lines we know exactly: plain characters and backspace (typing or a
    paste). Tab, arrows, history and other editing keys change the line in
    ways we can't see, so those lines go to vtysh untouched (they still get
    tips if vtysh rejects them)."""

    def __init__(self, filt: Filter):
        self.filt = filt
        self.line, self.known = "", True

    def feed(self, text: str) -> str:
        out = []
        for ch in text:
            if ch in "\r\n":
                out.append(self._enter(ch))
                self.line, self.known = "", True
            elif ch in "\x7f\b":
                self.line = self.line[:-1]
                out.append(ch)
            elif ch in (KILL_LINE, "\x03"):  # Ctrl-U / Ctrl-C: line gone
                self.line, self.known = "", True
                out.append(ch)
            elif ch == "?":  # vtysh shows help and keeps the line as it was
                out.append(ch)
            elif ch >= " ":
                self.line += ch
                out.append(ch)
            else:  # Tab, Esc (arrows, history), Ctrl-A/E/W/K…
                self.known = False
                out.append(ch)
        return "".join(out)

    def _enter(self, ch: str) -> str:
        if not self.known or not self.line.strip():
            return ch
        try:
            t = ios.translate(self.line)
        except Exception:
            t = None
        if not t:
            return ch
        for cmd in t["run"]:  # e.g. create loopback0 before `interface loopback0`
            subprocess.run(cmd.split(), capture_output=True, timeout=10)
        new = t["line"] if t["line"] is not None else ""
        self.filt.note(new, [t["note"]] if t["note"] else [])
        return KILL_LINE + new + ch


def main() -> int:
    pid, fd = pty.fork()
    if pid == 0:
        # vtysh's `ping` runs `ping` from PATH: ours sends 5 packets, like IOS
        os.environ["PATH"] = IOS_BIN + ":" + os.environ.get("PATH", "")
        os.execv(REAL_VTYSH, ["vtysh"])

    def sync_size(*_):
        try:
            size = fcntl.ioctl(0, termios.TIOCGWINSZ, b"\0" * 8)
            fcntl.ioctl(fd, termios.TIOCSWINSZ, size)
        except OSError:
            pass

    sync_size()
    signal.signal(signal.SIGWINCH, sync_size)

    saved = termios.tcgetattr(0)
    tty.setraw(0)
    filt = Filter()
    typed = Typed(filt)
    decode = codecs.getincrementaldecoder("utf-8")(errors="replace")
    decode_in = codecs.getincrementaldecoder("utf-8")(errors="replace")
    try:
        while True:
            timeout = 0.15 if filt.buf else None
            readable, _, _ = select.select([0, fd], [], [], timeout)
            if not readable:
                _write_all(1, filt.flush().encode())
                continue
            if 0 in readable:
                data = os.read(0, 4096)
                if not data:
                    break
                _write_all(fd, typed.feed(decode_in.decode(data)).encode())
            if fd in readable:
                try:
                    data = os.read(fd, 65536)
                except OSError:  # EIO: vtysh exited
                    data = b""
                if not data:
                    break
                _write_all(1, filt.feed(decode.decode(data)).encode())
        _write_all(1, filt.flush().encode())
    finally:
        termios.tcsetattr(0, termios.TCSAFLUSH, saved)
    _, status = os.waitpid(pid, 0)
    return os.waitstatus_to_exitcode(status)


if __name__ == "__main__":
    sys.exit(main())

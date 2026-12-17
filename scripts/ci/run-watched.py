#!/usr/bin/env python3
"""run-watched SOFT HARD -- command...

SOFT seconds of wall time: print one notice to stderr, keep running (never kills).
HARD seconds with NO progress: stop the command (SIGTERM, short grace, then SIGKILL) and everything it started, exit 124. Progress = any new output byte, or CPU time
used by (or a new process appearing in) the command's process tree. The tree is every process that is in the command's session, a
descendant by parent pid, or carries this run's unique token in its environment (HERDR_RUN_WATCHED_TOKEN, inherited through fork/exec).
The token is what finds a Postgres started by `pg_ctl start`: pg_ctl forks a setsid child that execs postgres and exits, so the
postmaster is reparented to init before any poll could walk the parent chain, but it keeps the environment. Processes that scrub
their environment or are owned by another user are not seen. A slow command that keeps printing or computing is never killed; a hung
one is.
Once the command itself has exited, survivors in the tree get a bounded grace (HERDR_WATCHED_ORPHAN_GRACE seconds, default 30, and
at most 2 s without any CPU progress), then the tree is stopped and the command's own status is returned.
SIGTERM/SIGINT/SIGHUP to this watchdog stop the whole tree (SIGTERM, brief wait, SIGKILL) and exit 128+signal.
Exit status is the command's (128+signal if it died of a signal), or 124 when killed as hung. Linux only (/proc).
"""
import math
import os
import select
import signal
import subprocess
import sys
import time

TICKS = os.sysconf("SC_CLK_TCK")
TERM_GRACE = 5.0
PAGE = os.sysconf("SC_PAGE_SIZE")


def read_stat(pid: int):
    """(ppid, session, cpu_seconds, starttime, state, pgrp) from /proc/<pid>/stat, or None if gone. comm may hold spaces/parens."""
    try:
        with open(f"/proc/{pid}/stat") as f:
            raw = f.read()
    except OSError:
        return None
    rest = raw[raw.rindex(")") + 2:].split()
    return int(rest[1]), int(rest[3]), (int(rest[11]) + int(rest[12])) / TICKS, int(rest[19]), rest[0], int(rest[2])


def snapshot() -> dict:
    out = {}
    for name in os.listdir("/proc"):
        if name.isdigit():
            st = read_stat(int(name))
            if st:
                out[int(name)] = st
    return out


class Tree:
    """The command's process tree, accumulated across polls so reparented descendants stay known."""

    def __init__(self, root: int, token: str, proc: "subprocess.Popen | None" = None):
        self.root = root
        self.proc = proc        # lets us tell whether the root has been reaped (its pid is then free for reuse)
        self.token = b"HERDR_RUN_WATCHED_TOKEN=" + token.encode()
        self.known: dict[int, int] = {root: -1}   # pid -> starttime (-1 until first seen)
        self.cpu: dict[tuple[int, int], float] = {}     # (pid, starttime) -> cpu seconds: a reused pid has no history
        self.tagged: dict[tuple[int, int], bool] = {}

    def has_token(self, pid: int, start: int) -> bool:
        """Only a positive answer is cached: a process can gain the token after we first look (a fork child reads as its parent's
        environment until it execs), so a negative must be re-checked on the next poll."""
        key = (pid, start)
        if key in self.tagged:
            return True
        try:
            with open(f"/proc/{pid}/environ", "rb") as f:
                found = self.token in f.read().split(b"\0")
        except OSError:
            return False
        if found:
            self.tagged[key] = True
        return found

    def note_cpu(self, pid: int, start: int, cpu: float) -> bool:
        """Record a member's CPU; True if it is new (pid, starttime) or its CPU rose."""
        key = (pid, start)
        rose = key not in self.cpu or cpu > self.cpu[key]
        self.cpu[key] = cpu
        return rose

    def poll(self) -> bool:
        """Refresh membership; return True if any member's CPU rose or a new member appeared."""
        snap = snapshot()
        self.tagged = {k: v for k, v in self.tagged.items() if snap.get(k[0], (0, 0, 0, None))[3] == k[1]}
        members = {p for p, st in snap.items() if self.known.get(p, st[3]) in (st[3], -1) and p in self.known and st[4] != "Z"}
        grew = True
        while grew:
            grew = False
            for p, st in snap.items():
                if p in members or st[4] == "Z":
                    continue
                if st[0] in members or st[1] == self.root or self.has_token(p, st[3]):
                    members.add(p); grew = True
        progress = False
        for p in members:
            st = snap[p]
            self.known[p] = st[3]
            if self.note_cpu(p, st[3], st[2]):
                progress = True
        self.known = {p: t for p, t in self.known.items() if p in members or p == self.root}
        self.cpu = {k: v for k, v in self.cpu.items() if k[0] in members and snap[k[0]][3] == k[1]}
        self.alive = {p for p in members if p != self.root}
        self.sample_resources(snap, members)
        return progress

    alive: set = set()
    # Resource peaks of the tree (for sizing the workflow cpus/mem labels): summed resident set (shared pages are counted once per
    # process, so this over-states a little, which is the safe side for a memory label), process count, and the most processes
    # runnable (state R) at one sample, a floor for the parallelism the run really used.
    peak_rss = peak_procs = peak_running = 0

    def sample_resources(self, snap: dict, members: set) -> None:
        rss = 0
        for p in members:
            try:
                with open(f"/proc/{p}/statm") as f:
                    rss += int(f.read().split()[1]) * PAGE
            except (OSError, ValueError, IndexError):
                pass
        self.peak_rss = max(self.peak_rss, rss)
        self.peak_procs = max(self.peak_procs, len(members))
        self.peak_running = max(self.peak_running, sum(1 for p in members if snap[p][4] == "R"))

    def signal_all(self, sig: int) -> None:
        for pid, start in list(self.known.items()):
            if pid == self.root:
                continue
            st = read_stat(pid)
            if st and st[3] == start:            # not a reused pid
                try:
                    os.kill(pid, sig)
                except (ProcessLookupError, PermissionError):
                    pass
        if self.group_is_ours():
            try:
                os.killpg(self.root, sig)
            except (ProcessLookupError, PermissionError):
                pass

    def group_is_ours(self) -> bool:
        """The root's pid is only safe to use as a pgid while it cannot have been reused: while the root is unreaped (an unreaped
        pid is never reused), or after reaping, only if a live process of ours (a known member, same start time, not the root pid
        itself, which may now be a stranger) still holds that group."""
        if self.proc is not None and self.proc.returncode is None:
            return True
        return any(p != self.root and st[5] == self.root and st[4] != "Z" and self.known.get(p) == st[3]
                   for p, st in snapshot().items())


def drain(fd: int, out: "Out", wait: float, deadline: float | None = None) -> bool:
    """Forward whatever the command has written (waiting up to `wait` s for the first byte); True at EOF. `deadline` (monotonic)
    bounds the call, so a tree that floods the pipe cannot hold the caller off forever."""
    while select.select([fd], [], [], wait)[0]:
        chunk = os.read(fd, 65536)
        if not chunk:
            return True
        out.write(chunk)
        wait = 0
        if deadline is not None and time.monotonic() >= deadline:
            break
    return False


def stop_tree(proc: subprocess.Popen, tree: Tree, out: "Out") -> None:
    """SIGTERM, grace, SIGKILL; the pipe is drained throughout so a handler's cleanup output is kept and never blocks on a full pipe."""
    fd = proc.stdout.fileno()
    eof = False
    tree.poll()
    tree.signal_all(signal.SIGTERM)
    deadline = time.monotonic() + TERM_GRACE
    while time.monotonic() < deadline and (proc.poll() is None or any(read_stat(p) for p in tree.alive)):
        if eof:
            time.sleep(0.1)
        else:
            eof = drain(fd, out, 0.1, deadline)
    tree.poll()
    tree.signal_all(signal.SIGKILL)
    proc.wait()
    if not eof:
        drain(fd, out, 0, time.monotonic() + 2.0)


class Out:
    """Forwards the command's output. main() forces fd 1 blocking, so a reader that truly stops will block the writer (and with
    it the watchdog's hang detection); that limitation predates this code and is out of scope. If the fd is non-blocking anyway
    (Out used on its own), EAGAIN waits for writability and retries the remainder. A gone reader (`| head -1`, EPIPE) or a
    closed/missing stdout means keep draining without forwarding, with one notice on stderr."""

    def __init__(self) -> None:
        self.broken = False

    def write(self, chunk: bytes) -> None:
        if self.broken:
            return
        try:
            fd = sys.stdout.fileno()
            view = memoryview(chunk)
            while view:
                try:
                    view = view[os.write(fd, view):]
                except BlockingIOError:
                    select.select([], [fd], [], 0.5)
        except (OSError, ValueError, AttributeError):     # EPIPE, EBADF, closed stdout, stdout is None
            self.broken = True
            try:
                print("[run-watched] output no longer forwarded (reader gone or stdout closed); the command keeps running", file=sys.stderr)
            except (OSError, ValueError):
                pass
            try:
                os.dup2(os.open(os.devnull, os.O_WRONLY), 1)     # so interpreter shutdown does not flush into the dead pipe
            except OSError:
                pass


def usage_error(message: str) -> None:
    print(f"run-watched: {message}\n\n{__doc__}", file=sys.stderr)


def parse_args(argv: list[str]) -> tuple[float, float, list[str]] | None:
    """(soft, hard, command) or None after printing a usage error."""
    if len(argv) < 4 or argv[2] != "--":
        usage_error("usage: run-watched SOFT HARD -- command...")
        return None
    try:
        soft, hard = float(argv[0]), float(argv[1])
    except ValueError:
        usage_error(f"usage: SOFT and HARD must be numbers of seconds, got {argv[0]!r} and {argv[1]!r}")
        return None
    if not (math.isfinite(soft) and math.isfinite(hard) and soft >= 0 and hard > 0):
        usage_error("usage: SOFT must be >= 0 and HARD > 0 (finite seconds)")
        return None
    return soft, hard, argv[3:]


def main() -> int:
    parsed = parse_args(sys.argv[1:])
    if parsed is None:
        return 2
    soft, hard, cmd = parsed
    token = f"{os.getpid()}-{time.time_ns()}"
    try:
        orphan_grace = float(os.environ.get("HERDR_WATCHED_ORPHAN_GRACE", "30"))     # parsed before the spawn: a bad value must not orphan it
        if not (math.isfinite(orphan_grace) and orphan_grace >= 0):
            raise ValueError
    except ValueError:
        usage_error("HERDR_WATCHED_ORPHAN_GRACE must be a finite number of seconds >= 0")
        return 2
    try:
        os.set_blocking(1, True)        # a non-blocking stdout inherited from the caller would turn a slow reader into lost output
    except OSError:
        pass
    got: list[int] = []         # first signal received; the loop acts on it (nothing blocking runs in the handler)

    def on_signal(signum, _frame):
        if not got:
            got.append(signum)

    for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):      # before the spawn: no window where a signal kills us and orphans it
        signal.signal(s, on_signal)
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True,
                                env={**os.environ, "HERDR_RUN_WATCHED_TOKEN": token})
    except OSError as e:
        print(f"run-watched: cannot start {cmd[0]!r}: {e.strerror or e}", file=sys.stderr)
        return 127 if isinstance(e, FileNotFoundError) else 126
    tree = Tree(proc.pid, token, proc)

    out = Out()
    start = last_progress = time.monotonic()
    root_exited_at = last_orphan_progress = None
    warned = eof = False
    fd = proc.stdout.fileno()
    try:
        while True:
            if got:
                print(f"[run-watched] received signal {got[0]}; stopping the command", file=sys.stderr)
                return 128 + got[0]         # the finally block stops the tree
            if not eof:
                ready, _, _ = select.select([fd], [], [], 1.0)
                if ready:
                    chunk = os.read(fd, 65536)
                    if chunk:
                        out.write(chunk)
                        last_progress = time.monotonic()
                    else:
                        eof = True
            else:
                time.sleep(0.5)     # EOF is readable forever: do not spin on select
            now = time.monotonic()
            progressed = tree.poll()
            if proc.poll() is not None:
                if root_exited_at is None:
                    root_exited_at = last_orphan_progress = now
                if progressed:
                    last_orphan_progress = now
                if not tree.alive or now - last_orphan_progress >= 2.0 or now - root_exited_at >= orphan_grace:
                    drain(fd, out, 0, time.monotonic() + 2.0)     # what the command wrote before exiting
                    rc = proc.returncode
                    return 128 - rc if rc < 0 else rc       # the finally block stops any survivors
                continue
            if progressed:
                last_progress = now
            if not warned and now - start >= soft:
                warned = True
                print(f"[run-watched] still running after {soft:g}s (soft limit; not killing)", file=sys.stderr)
            if now - last_progress >= hard:
                print(f"[run-watched] no output and no CPU for {hard:g}s -- hung; killing", file=sys.stderr)
                return 124          # the finally block stops the tree: SIGTERM, grace, SIGKILL
    finally:
        stop_tree(proc, tree, out)
        try:
            print(f"[run-watched] resources: peak tree RSS {tree.peak_rss // (1 << 20)} MiB, peak {tree.peak_procs} processes, "
                  f"peak {tree.peak_running} runnable at once, wall {time.monotonic() - start:.0f}s", file=sys.stderr)
        except (OSError, ValueError):
            pass


if __name__ == "__main__":
    raise SystemExit(main())

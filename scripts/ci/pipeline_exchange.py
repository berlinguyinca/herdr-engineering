#!/usr/bin/env python3
"""Per-pipeline decisions and verdicts shared between Woodpecker workflows of ONE pipeline.

Woodpecker workflows share no workspace, so the sharded unit gates and their aggregate meet in an exchange directory on the shared CI
store (the rw mount the dependency cache and the flaky-test state already use):

    <root>/<owner>/<repo>/<CI_PIPELINE_NUMBER>/

    pin-main <group> <target> <sha>                 first writer wins: the main SHA every workflow of this pipeline merges
    scope-decide <group> <target> <target-sha> <base> <head> run|exempt <reason>   (changed files on stdin) first writer wins
    scope-get <group>                               print "verdict\\nid\\nreason"; exit 4 when no record exists yet
    publish <group> <workflow> ok|failed|exempt     a shard's verdict, stamped with the decision id it ran under
    verify <group> <workflow>...                    the aggregate: all published, none failed, one id, status matches the record
    cleanup <group> <workflow>...                   remove this pipeline's files for the group, by exact path
    prune                                           remove THIS repo's stale pipeline directories (best effort, always exit 0)

Why: scripts/ci/unit-gates-applicable.sh used to diff against the target branch in every shard. If main moved between two shards, one
could run while another exempted, and the aggregate went red spuriously or green with a shard that never ran.

Rules. A record is written to a private temp file and hard-linked into place (os.link fails if the target exists), so exactly one
writer wins and no reader sees a partial file. The id is a content hash, verified on every read. Any error means RUN: callers treat a
non-zero exit other than 4 as "run the suite", never as "exempt". The pipeline number is mandatory and there is no shared fallback
path, so two pipelines never touch each other's files.

Where. Every record carries the host, Slurm cluster and filesystem that wrote it, and a missing record is reported with the
reader's host, cluster, filesystem and the exact path. Hive (Quobyte) and whiteale (BeeGFS) mount DIFFERENT filesystems at the same
/home/wohlgemuth/woodpecker path, so a workflow on one cluster never sees what a workflow on the other wrote (pipelines 164 and 205):
every workflow of a group must run on one cluster (the unit workflows carry `egress: whiteale` for that).

Retention. A pipeline that never reached its aggregate (cancelled, superseded, a workflow that died) leaves its directory behind, and the
ui group's records live in the same directory. `prune`, run by the unit-gates aggregate after its own verification, removes
<root>/<owner>/<repo>/<N> only when N is all digits, N is not this pipeline, the entry is a real directory (never a symlink) directly
under this repo's directory, and the directory AND everything in it is older than HERDR_EXCHANGE_RETENTION_DAYS (default 7, an integer
>= 1; anything else refuses to prune). The newest mtime inside counts, so a running pipeline is never touched. At most
HERDR_EXCHANGE_PRUNE_MAX (default 200) directories are removed per run. Any problem only logs a warning: pruning never changes a verdict.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import socket
import stat
import sys
import tempfile
import time
from pathlib import Path

DEFAULT_ROOT = "/home/wohlgemuth/woodpecker/ci/state/herdr/pipeline-exchange"
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
ALWAYS_RUN = "always-run"  # the decision id of a pipeline whose event never exempts (push to main, manual)
RUNS = {"run", "exempt"}


class ExchangeError(Exception):
    pass


def _name(value: str, what: str) -> str:
    if not NAME.match(value or "") or value in {".", ".."}:
        raise ExchangeError(f"{what} {value!r} is not a plain name")
    return value


def pipeline_dir(env: dict[str, str] | None = None) -> Path:
    env = os.environ if env is None else env
    number = env.get("CI_PIPELINE_NUMBER", "")
    if not re.fullmatch(r"[0-9]+", number):
        raise ExchangeError("CI_PIPELINE_NUMBER is required: the exchange is per pipeline, never shared")
    owner, name = env.get("CI_REPO_OWNER", ""), env.get("CI_REPO_NAME", "")
    if not (owner and name) and "/" in env.get("CI_REPO", ""):
        owner, name = env["CI_REPO"].split("/", 1)
    root = Path(env.get("HERDR_CI_EXCHANGE") or DEFAULT_ROOT)
    return root / _name(owner, "CI_REPO_OWNER") / _name(name, "CI_REPO_NAME") / number


def event(env: dict[str, str] | None = None) -> str:
    env = os.environ if env is None else env
    return env.get("CI_PIPELINE_EVENT") or env.get("CI_EVENT") or ""


def decision_id(record: dict) -> str:
    keys = ("gate", "targetBranch", "targetSha", "baseSha", "headSha", "verdict", "reason", "files")
    canon = json.dumps([record.get(k) for k in keys], separators=(",", ":"))
    return hashlib.sha256(canon.encode()).hexdigest()[:16]


def _mount_of(path: Path) -> str:
    """'<fstype> <source>' of the mount holding path (longest mount-point prefix in /proc/self/mountinfo), or 'unknown'."""
    try:
        target = os.path.realpath(path)
        best, found = -1, "unknown"
        with open("/proc/self/mountinfo") as fh:
            for line in fh:
                left, _, right = line.partition(" - ")
                fields, tail = left.split(), right.split()
                if len(fields) < 5 or len(tail) < 2:
                    continue
                mnt = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), fields[4])  # mountinfo octal escapes
                # >=: of two mounts at one point (autofs with the real filesystem on top) the later, visible one wins.
                if (target == mnt or target.startswith(mnt.rstrip("/") + "/")) and len(mnt) >= best:
                    best, found = len(mnt), f"{tail[0]} {tail[1]}"
        return found
    except OSError:
        return "unknown"


def _diagnostic_label(value: object) -> str:
    """Job metadata is untrusted. Only short labels can enter text logs."""
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9._-]{1,96}", value) else "unknown"


def where(path: Path | None = None, env: dict[str, str] | None = None) -> dict[str, str]:
    """Who is looking: host, Slurm cluster and job, and the filesystem under the exchange root. Diagnostics only: never raises."""
    env = os.environ if env is None else env
    store = "unknown"
    try:
        probe = path if path is not None else Path(env.get("HERDR_CI_EXCHANGE") or DEFAULT_ROOT)
        while not probe.exists() and probe != probe.parent:
            probe = probe.parent
        store = _diagnostic_label(_mount_of(probe).split(" ",1)[0])
    except (OSError, ValueError):
        pass
    job = env.get("SLURM_JOB_ID") or ""
    return {"host": _diagnostic_label(socket.gethostname().split(".")[0]),
            "cluster": _diagnostic_label(env.get("SLURM_CLUSTER_NAME")),
            "slurmJob": job if re.fullmatch(r"[0-9_]{1,48}", job) else "", "store": store}


def describe(w: object) -> str:
    """A record's writer as text; anything that is not a dict (the store is writable by PR jobs) reads as unknown."""
    w = w if isinstance(w, dict) else {}
    return " ".join(f"{field}={_diagnostic_label(w.get(field))}" for field in ("host", "cluster", "store"))


def missing(what: str, path: Path, env: dict[str, str] | None = None) -> str:
    return (f"{what} missing: {path} does not exist as seen from {describe(where(path, env))}. Either the workflow never published "
            f"(it failed or was cancelled first), or it ran on another cluster and wrote to that cluster's filesystem (hive Quobyte and "
            f"whiteale BeeGFS differ at this path); compare the cluster= its publish line printed")


def _mkstemp(path: Path) -> tuple[int, str]:
    """A concurrent cleanup may remove the (empty) pipeline directory between mkdir and mkstemp: retry the pair."""
    for attempt in range(5):
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            return tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
        except FileNotFoundError:
            if attempt == 4:
                raise
    raise AssertionError("unreachable")


def _load(path: Path) -> dict:
    """A JSON object, or ExchangeError: valid JSON that is not an object (a planted `[]`) is as unusable as garbage."""
    data = json.loads(path.read_text())
    if not isinstance(data, dict):
        raise ExchangeError(f"{path} is not a JSON object")
    return data


def _write_first(path: Path, record: dict) -> None:
    """Atomic, exclusive create: temp file then hard link. An existing file always wins."""
    fd, tmp = _mkstemp(path)
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(record, fh, sort_keys=True)
            fh.write("\n")
        try:
            os.link(tmp, path)
        except FileExistsError:
            pass
    finally:
        os.unlink(tmp)


def _write_replace(path: Path, record: dict) -> None:
    fd, tmp = _mkstemp(path)
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(record, fh, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def read_scope(group: str, env: dict[str, str] | None = None) -> dict | None:
    path = pipeline_dir(env) / f"{_name(group, 'group')}-scope.json"
    if not path.exists():
        return None
    record = _load(path)
    if (record.get("verdict") not in RUNS or not isinstance(record.get("files"), list)
            or record.get("gate") != group or record.get("id") != decision_id(record)):
        raise ExchangeError(f"scope record {path} is malformed or its id does not match its content")
    # The store is rw for pull_request jobs, so a record is only believed for the commit this pipeline is actually running: a record
    # planted under a future pipeline number cannot carry that pipeline's head SHA.
    commit = (os.environ if env is None else env).get("CI_COMMIT_SHA", "")
    if commit and record.get("headSha") != commit:
        raise ExchangeError(f"scope record {path} was recorded for commit {record.get('headSha')}, this pipeline runs {commit}")
    return record


def decide_scope(group: str, target: str, target_sha: str, base: str, head: str, verdict: str, reason: str,
                 files: list[str], env: dict[str, str] | None = None) -> dict:
    if verdict not in RUNS:
        raise ExchangeError("verdict must be run or exempt")
    record = {"gate": group, "targetBranch": target, "targetSha": target_sha, "baseSha": base, "headSha": head,
              "verdict": verdict, "reason": reason, "files": files}
    record["id"] = decision_id(record)
    _write_first(pipeline_dir(env) / f"{_name(group, 'group')}-scope.json", record)
    return read_scope(group, env)  # what is on disk, ours or the winner's


def pin_main(group: str, target: str, sha: str, env: dict[str, str] | None = None) -> str:
    if not re.fullmatch(r"[0-9a-f]{40,64}", sha):
        raise ExchangeError(f"{sha!r} is not a commit SHA")
    path = pipeline_dir(env) / f"{_name(group, 'group')}-main-pin.json"
    commit = (os.environ if env is None else env).get("CI_COMMIT_SHA", "")
    _write_first(path, {"targetBranch": target, "sha": sha, "headSha": commit})
    pin = _load(path)
    if pin.get("targetBranch") != target or not re.fullmatch(r"[0-9a-f]{40,64}", str(pin.get("sha"))):
        raise ExchangeError(f"main pin {path} is malformed")
    if commit and pin.get("headSha") != commit:   # same rule as the scope record: believed only for this pipeline's own commit
        raise ExchangeError(f"main pin {path} was recorded for commit {pin.get('headSha')}, this pipeline runs {commit}")
    return pin["sha"]


def _decision_for(group: str, env: dict[str, str] | None) -> tuple[str, dict | None]:
    if event(env) != "pull_request":
        return ALWAYS_RUN, None
    record = read_scope(group, env)
    if record is None:
        raise ExchangeError(f"no scope record for {group}: this pipeline never recorded a decision; "
                            + missing("scope record", pipeline_dir(env) / f"{group}-scope.json", env))
    return record["id"], record


def publish(group: str, workflow: str, status: str, env: dict[str, str] | None = None) -> Path:
    if status not in {"ok", "failed", "exempt"}:
        raise ExchangeError("status must be ok, failed or exempt")
    _name(workflow, "workflow")
    try:
        decision, record = _decision_for(group, env)
    except (ExchangeError, ValueError, OSError):
        if status == "exempt":
            raise  # an exemption is only ever valid against a readable record
        decision, record = "none", None  # a verdict must not be lost; the aggregate will see the missing id and fail
    if status == "exempt" and (record is None or record["verdict"] != "exempt"):
        raise ExchangeError(f"{workflow} cannot publish exempt: the pipeline's decision is not an exemption")
    path = pipeline_dir(env) / workflow / "verdict.json"
    _write_replace(path, {"group": group, "workflow": workflow, "status": status, "decision": decision,
                          "headSha": (os.environ if env is None else env).get("CI_COMMIT_SHA", ""), "writer": where(path, env)})
    return path


def verify(group: str, workflows: list[str], env: dict[str, str] | None = None) -> list[str]:
    """Returns the list of problems; empty means every shard published, none failed, all under one matching decision."""
    problems: list[str] = []
    base = pipeline_dir(env)
    try:
        want, record = _decision_for(group, env)
    except (ExchangeError, ValueError, OSError) as exc:
        # No readable decision means every shard failed open and RAN the suite (an exemption can only be published against a readable
        # record). That is a pass only if every shard really published ok; a missing or failed shard is still red.
        print(f"verify: note: no readable decision ({exc}); every shard must have run the suite")
        for wf in workflows:
            file = base / _name(wf, "workflow") / "verdict.json"
            try:
                v = _load(file)
                status = v.get("status")
                commit = (os.environ if env is None else env).get("CI_COMMIT_SHA", "")
                if commit and v.get("headSha") != commit:
                    status = f"verdict for another commit {v.get('headSha')}"
            except FileNotFoundError:
                problems.append(f"{wf}: published no verdict: " + missing("verdict", file, env))
                continue
            except (OSError, ValueError, ExchangeError) as exc:
                problems.append(f"{wf}: unreadable verdict {file}: {exc}")
                continue
            print(f"verify: {wf}: status={status} written by {describe(v.get('writer'))}")
            if status != "ok":
                problems.append(f"{wf}: {status} without a readable decision")
        return problems
    for wf in workflows:
        file = base / _name(wf, "workflow") / "verdict.json"
        try:
            v = _load(file)
        except FileNotFoundError:
            problems.append(f"{wf}: published no verdict: " + missing("verdict", file, env))
            continue
        except (OSError, ValueError, ExchangeError) as exc:
            problems.append(f"{wf}: unreadable verdict {file}: {exc}")
            continue
        status, decision = v.get("status"), v.get("decision")
        commit = (os.environ if env is None else env).get("CI_COMMIT_SHA", "")
        if commit and v.get("headSha") != commit:
            problems.append(f"{wf}: verdict was published for commit {v.get('headSha')}, this pipeline runs {commit}")
            continue
        print(f"verify: {wf}: status={status} decision={decision} written by {describe(v.get('writer'))}")
        if status == "failed":
            problems.append(f"{wf}: failed")
        elif status not in {"ok", "exempt"}:
            problems.append(f"{wf}: unknown status {status!r}")
        if decision == "none" and status == "ok":
            # The shard could not read the decision when it published, so it failed open and ran the whole suite, which passed: more
            # than the decision required, never a reason to go red.
            print(f"verify: note: {wf} published without a decision id (fail-open fallback) and ran the suite; it passed")
        elif decision != want:
            problems.append(f"{wf}: ran under decision {decision!r}, the pipeline's decision is {want!r}")
        if record is not None and status in {"ok", "exempt"}:
            if record["verdict"] == "exempt" and status != "exempt":
                # A shard that fell back to running (it failed open on an exchange error) ran MORE than the decision required and its
                # suite passed; that is never a reason to go red. Say so instead.
                print(f"verify: note: {wf} ran the suite although decision {want} exempts it (fail-open fallback); it passed")
            if record["verdict"] == "run" and status == "exempt":
                problems.append(f"{wf}: exempted although the decision {want} says run")
        if record is None and status == "exempt":
            problems.append(f"{wf}: exempted on an event that never exempts")
    print(f"verify: decision {want}" + (f" ({record['verdict']}: {record['reason']})" if record else " (event always runs)"))
    return problems


def cleanup(group: str, workflows: list[str], env: dict[str, str] | None = None) -> None:
    """Remove exactly this pipeline's files for the group (by exact path), then the directory if it is now empty."""
    base = pipeline_dir(env)
    _name(group, "group")
    for name in (f"{group}-scope.json", f"{group}-main-pin.json"):
        (base / name).unlink(missing_ok=True)
    for wf in workflows:
        d = base / _name(wf, "workflow")
        (d / "verdict.json").unlink(missing_ok=True)
        try:
            d.rmdir()
        except OSError:
            pass
    try:
        base.rmdir()  # never recursive: another group's files keep the directory alive
    except OSError:
        pass


def _newest_mtime(directory: Path) -> float:
    """Newest mtime of the directory and everything under it. Symlinks are never followed (lstat). Raises OSError on any error."""
    def fail(exc: OSError) -> None:
        raise exc
    newest = os.lstat(directory).st_mtime
    for top, dirs, files in os.walk(directory, followlinks=False, onerror=fail):
        for name in [*dirs, *files]:
            newest = max(newest, os.lstat(os.path.join(top, name)).st_mtime)
    return newest


def _is_real_dir(path: Path | str) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISDIR(st.st_mode)


def prune(env: dict[str, str] | None = None, now: float | None = None) -> dict:
    """Remove this repo's stale pipeline directories. Never raises: returns {removed, kept, failed, capped, refused, warnings}."""
    env = os.environ if env is None else env
    result: dict = {"removed": [], "kept": 0, "failed": 0, "capped": False, "refused": None, "warnings": []}
    days_text = env.get("HERDR_EXCHANGE_RETENTION_DAYS") or "7"
    max_text = env.get("HERDR_EXCHANGE_PRUNE_MAX") or "200"
    if not re.fullmatch(r"[1-9][0-9]{0,4}", days_text):
        result["refused"] = f"HERDR_EXCHANGE_RETENTION_DAYS={days_text!r} is not an integer >= 1"
        return result
    if not re.fullmatch(r"[0-9]{1,6}", max_text):
        result["refused"] = f"HERDR_EXCHANGE_PRUNE_MAX={max_text!r} is not an integer"
        return result
    try:
        current = pipeline_dir(env)
    except ExchangeError as exc:
        result["refused"] = str(exc)
        return result
    repo_dir = current.parent
    cutoff = (time.time() if now is None else now) - int(days_text) * 86400
    # Never walk through a symlinked owner or repo directory.
    if not (_is_real_dir(repo_dir.parent) and _is_real_dir(repo_dir)):
        return result
    try:
        names = sorted((n for n in os.listdir(repo_dir) if re.fullmatch(r"[0-9]{1,12}", n) and int(n) != int(current.name)), key=int)
    except OSError as exc:
        result["warnings"].append(f"cannot list {repo_dir}: {exc}")
        return result
    for name in names:
        path = repo_dir / name
        if not _is_real_dir(path):
            continue
        try:
            newest = _newest_mtime(path)
        except OSError as exc:
            result["warnings"].append(f"kept {path}: cannot read its mtimes ({exc})")  # a failed probe proves nothing about age
            result["kept"] += 1
            continue
        if newest >= cutoff:
            result["kept"] += 1
            continue
        if len(result["removed"]) >= int(max_text):
            result["capped"] = True
            break
        try:
            shutil.rmtree(path)
        except OSError as exc:
            result["failed"] += 1
            result["warnings"].append(f"could not remove {path}: {exc}")
            continue
        if os.path.lexists(path):
            result["failed"] += 1
            result["warnings"].append(f"could not remove {path}")
        else:
            result["removed"].append(name)
    return result


def prune_and_log(env: dict[str, str] | None = None) -> None:
    """Runs prune and reports; never raises and never changes an exit code."""
    env = os.environ if env is None else env
    try:
        r = prune(env)
        if r["refused"]:
            print(f"pipeline_exchange: warning: prune: {r['refused']}; not pruning", file=sys.stderr)
            return
        for w in r["warnings"]:
            print(f"pipeline_exchange: warning: prune: {w}", file=sys.stderr)
        cap = f", stopped at the per-run cap of {env.get('HERDR_EXCHANGE_PRUNE_MAX') or '200'}" if r["capped"] else ""
        print(f"pruned {len(r['removed'])} stale pipeline dir(s) older than {env.get('HERDR_EXCHANGE_RETENTION_DAYS') or '7'} day(s) "
              f"(kept {r['kept']} recent, {r['failed']} failed{cap})")
    except Exception as exc:  # noqa: BLE001 - pruning is best effort by contract
        print(f"pipeline_exchange: warning: prune failed: {exc}", file=sys.stderr)


def main(argv: list[str]) -> int:
    cmd, args = (argv[0] if argv else ""), argv[1:]
    try:
        if cmd == "pin-main" and len(args) == 3:
            print(pin_main(*args))
        elif cmd == "scope-get" and len(args) == 1:
            r = read_scope(args[0])
            if r is None:
                return 4
            print(f"{r['verdict']}\n{r['id']}\n{r['reason']}")
        elif cmd == "scope-decide" and len(args) == 7:
            files = [line for line in sys.stdin.read().split("\n") if line]
            r = decide_scope(*args, files)
            print(f"{r['verdict']}\n{r['id']}\n{r['reason']}")
        elif cmd == "publish" and len(args) == 3:
            path = publish(*args)
            print(f"published {args[1]}={args[2]} to {path} from {describe(where(path))}")
        elif cmd == "verify" and len(args) >= 2:
            # The shards ran on other hosts: a network filesystem may show a file another node just wrote a moment late. Re-read until
            # everything is there or the grace period ends; a verdict that is really missing, failed or mismatched is still red.
            print(f"verify: reading {pipeline_dir()} from {describe(where(pipeline_dir()))}")
            deadline = time.monotonic() + float(os.environ.get("HERDR_EXCHANGE_WAIT_SECONDS", "120"))
            while True:
                problems = verify(args[0], args[1:])
                if not problems or time.monotonic() >= deadline:
                    break
                print(f"verify: not yet consistent ({len(problems)} problem(s)); re-reading", file=sys.stderr)
                time.sleep(float(os.environ.get("HERDR_EXCHANGE_POLL_SECONDS", "5")))
            if problems:
                base = pipeline_dir()
                print(f"verify: contents of {base}:", file=sys.stderr)
                for f in sorted(base.rglob("*")) if base.exists() else []:
                    print(f"verify:   {f.relative_to(base)}", file=sys.stderr)
            for p in problems:
                print(f"verify: FAILED: {p}", file=sys.stderr)
            return 1 if problems else 0
        elif cmd == "cleanup" and len(args) >= 1:
            cleanup(args[0], args[1:])
        elif cmd == "prune" and not args:
            prune_and_log()
        else:
            print(__doc__, file=sys.stderr)
            return 2
    except (ExchangeError, ValueError, OSError) as exc:
        print(f"pipeline_exchange: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

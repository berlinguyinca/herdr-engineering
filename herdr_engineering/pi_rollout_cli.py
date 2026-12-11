"""CLI for `herdr-eng pi-rollout` (plan | build | stage | restart | doctor | run). See docs/operations/pi-rollout.md."""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import date
from pathlib import Path

from . import pi_rollout as pr
from .errors import HerdrEngineeringError


# Resolved when a subcommand runs, never at import: `herdr-eng` imports this module for every command, and a host
# where the home directory cannot be resolved must still get a clean error from the command it ran.
def _default_checkout() -> Path:
    return Path.home() / "src" / "pi-engineering"


def _default_worktree_root() -> Path:
    return Path.home() / ".local" / "share" / "worktrees" / "pi-engineering-rollout"


def _log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def _machines(args) -> list[str | None]:
    return list(args.machine) if args.machine else [None]


def _home(args) -> Path:
    return Path(args.home) if args.home else Path.home()


def _out(args, data: dict) -> None:
    if args.json:
        print(json.dumps(data, indent=1, sort_keys=True))


def _render_plan(rep: dict) -> str:
    lines = [f"installed revision: {rep['installed_revision'] or 'unknown'}",
             f"installed deploy branch: {rep['installed_deploy_branch'] or 'not found among origin/deploy/*'}",
             f"target revision: {rep['target_revision'] or 'none (pass --revision, or run build)'}"]
    lines.append(f"{'MACHINE':10} {'PANE':8} {'STATUS':8} {'SESSION':38} {'SOURCE':14} {'PI_ENG_REV':13} ACTION")
    for p in rep["panes"]:
        lines.append(f"{(p['machine'] or 'local'):10} {p['pane_id']:8} {p['status']:8} {(p['session_id'] or '-'):38} "
                     f"{p['session_source']:14} {(p['pi_eng_rev'] or '-')[:12]:13} {p['action']}")
    lines.append("restart order (canary first): " + (", ".join(rep["restart_order"]) or "-"))
    lines.append("plan is a dry run: nothing was changed")
    return "\n".join(lines)


def _plan(args) -> dict:
    info = pr.installed_info(_home(args))
    installed = info.get("revision")
    checkout = Path(args.checkout) if args.checkout else _default_checkout()
    base = pr.find_deploy_branch(checkout, installed) if installed and checkout.is_dir() else None
    panes = [p for m in _machines(args) for p in pr.Herdr(m).panes() if not args.pane or p.pane_id in args.pane]
    if args.canary and len(_machines(args)) > 1:
        raise pr.RolloutError("--canary is a pane id, ambiguous across machines: use one --machine")
    return pr.plan_report(installed, base, args.revision, panes, args.canary)


def cmd_plan(args) -> int:
    rep = _plan(args)
    print(json.dumps(rep, indent=1, sort_keys=True) if args.json else _render_plan(rep))
    return 0


def _build(args) -> dict:
    installed = pr.installed_info(_home(args)).get("revision")
    checkout = Path(args.checkout) if args.checkout else _default_checkout()
    if not installed:
        raise pr.RolloutError("no installed pi revision in installed.json")
    branch = pr.deploy_branch_name(args.date or date.today().isoformat(), args.topic)
    if not args.dry_run:
        pr.git(checkout, "fetch", "-q", "origin")      # fetch first: the base is resolved against fresh refs
    base_name = args.base or pr.find_deploy_branch(checkout, installed)
    if not base_name:
        raise pr.RolloutError(f"no origin/deploy/* branch has tip {installed}; fetch, or pass --base")
    if args.dry_run:
        return {"status": "dry-run", "branch": branch, "base": base_name, "previous_revision": installed}
    if pr.git(checkout, "rev-parse", f"{base_name}^{{commit}}") != installed:
        raise pr.RolloutError(f"{base_name} is not at the installed revision {installed[:12]}; pass the matching --base")
    base = installed                                   # build from the immutable installed commit
    res = pr.build_deploy_branch(checkout, base, branch, (Path(args.worktree_root) if args.worktree_root else _default_worktree_root()), push=not args.no_push, log=_log)
    res["previous_revision"] = installed
    return res


def cmd_build(args) -> int:
    res = _build(args)
    print(json.dumps(res, indent=1, sort_keys=True))
    return 0 if res["status"] in ("built", "dry-run") else 1


def cmd_stage(args) -> int:
    if not args.revision:
        print("stage needs --revision <40hex>", file=sys.stderr)
        return 2
    if args.dry_run:
        print(json.dumps({"dry_run": True, "would_stage": args.revision}))
        return 0
    res = pr.stage(args.revision, _home(args), Path(args.stage_script) if args.stage_script else None)
    print(json.dumps(res, indent=1, sort_keys=True))
    return 0


def _restart(args, target: str, previous: str | None, staged_at: float, out: dict | None = None) -> dict:
    if any(m is not None for m in _machines(args)) and not args.remote_staged:
        raise pr.RolloutError("staging is local only: stage the revision on each remote machine first, "
                              "then pass --remote-staged to restart its panes")
    timing = pr.Timing(idle_timeout=args.idle_timeout)
    script = Path(args.stage_script) if args.stage_script else None
    return pr.run_restart(_machines(args), target, previous, staged_at, timing, canary=args.canary,
                          only=args.pane or None, send_continue=args.cont,
                          restage=lambda rev: pr.stage(rev, _home(args), script), log=_log, out=out)


def _record(args, target, previous, res, extra=None) -> Path:
    rec = {"revision": target, "previous_revision": previous, "machines": [m or "local" for m in _machines(args)],
           "panes": res["panes"], "rollback": res["rollback"], "stopped": res["stopped"],
           "continue": bool(args.cont), "finished_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), **(extra or {})}
    return pr.write_record(rec, Path(args.state_dir) if args.state_dir else None)


def cmd_restart(args) -> int:
    target = args.revision or pr.installed_info(_home(args)).get("revision")
    if not target:
        print("no --revision and no installed revision", file=sys.stderr)
        return 2
    if args.dry_run:
        args.revision = target
        return cmd_plan(args)
    if all(m is None for m in _machines(args)):
        pr.verify_staged(target, _home(args))  # installed.json AND settings.json packages must point at it
    installed_json = _home(args) / ".local/share/herdr-engineering/pi/installed.json"
    staged_at = installed_json.stat().st_mtime if installed_json.exists() else time.time()
    return _restart_and_report(args, target, args.previous, staged_at)


def _restart_and_report(args, target, previous, staged_at, extra=None) -> int:
    """Restart, and always write the JSON record: an unexpected error is recorded as a stop, then re-raised."""
    for label, rev in (("revision", target), ("previous revision", previous)):
        if rev is not None and not pr.REV_RE.fullmatch(rev):   # checked before any pane is touched
            raise pr.RolloutError(f"{label} must be 40 lowercase hex characters, got {rev!r}")
    res = {"panes": [], "rollback": None, "stopped": None}
    try:
        _restart(args, target, previous, staged_at, out=res)   # fills res in place: partial results survive an error
    except BaseException as e:
        res["stopped"] = f"aborted: {type(e).__name__}: {e}"
        raise
    finally:
        path = _record(args, target, previous, res, extra)
        print(json.dumps({**res, "record": str(path)}, indent=1, sort_keys=True))
    return 1 if res["stopped"] or any(p["result"] == "failed" or p.get("continue_sent") is False for p in res["panes"]) else 0


def _canary_agent(args):
    return next((p for p in pr.Herdr(None).panes() if p.pane_id == args.canary), None)


def cmd_run(args) -> int:
    if args.dry_run:
        rep = _plan(args)
        if not args.revision:
            rep["build"] = _build(args)
        print(json.dumps(rep, indent=1, sort_keys=True) if args.json else _render_plan(rep))
        return 0
    if any(m is not None for m in _machines(args)):
        raise pr.RolloutError("run is local only (build and staging happen here): stage on each remote machine, "
                              "then use `restart --machine LABEL --remote-staged`")
    if args.canary and args.canary not in {p.pane_id for p in pr.Herdr(None).panes()
                                           if not args.pane or p.pane_id in args.pane}:
        raise pr.RolloutError(f"canary {args.canary} is not a selected pi pane; nothing was built or staged")
    if args.canary and args.revision:
        why = pr.refuse_current_canary(_canary_agent(args), args.revision)
        if why:
            raise pr.RolloutError(why)
    previous = pr.installed_info(_home(args)).get("revision")
    target = args.revision
    if not target:
        built = _build(args)
        print(json.dumps(built, indent=1, sort_keys=True))
        if built["status"] != "built":
            return 1
        target = built["revision"]
        why = pr.refuse_current_canary(_canary_agent(args), target) if args.canary else None
        if why:
            raise pr.RolloutError(why + " (built and pushed, not staged)")
    staged_at = time.time()
    staged = pr.stage(target, _home(args), Path(args.stage_script) if args.stage_script else None)
    return _restart_and_report(args, target, previous, staged_at, {"staged": staged})


def cmd_doctor(args) -> int:
    rc = 0
    for m in _machines(args):
        h = pr.Herdr(m)
        rep = pr.doctor(h)
        if not rep["pi_integration_installed"] and args.install_integration and not args.dry_run:
            h.integration_install_pi()
            rep = {**pr.doctor(h), "installed_now": True}
        print(json.dumps(rep, sort_keys=True) if args.json else
              f"{m or 'local'}: herdr pi integration {'installed' if rep['pi_integration_installed'] else 'NOT installed'}"
              f" ({rep['line']})" + ("" if rep["pi_integration_installed"] else
                                     "; run doctor --install-integration (session ids otherwise come from pane read)"))
        rc |= 0 if rep["pi_integration_installed"] else 1
    return rc


def _wrap(fn):
    def run(args) -> int:
        try:
            return fn(args)
        except HerdrEngineeringError as e:
            print(f"pi-rollout: {e}", file=sys.stderr)
            return 1
    return run


def register(sub) -> None:
    p = sub.add_parser("pi-rollout", help="build, stage and restart pi-engineering in herdr pi panes (default: plan)")
    p.set_defaults(func=_wrap(cmd_plan), pi_cmd=None)
    csub = p.add_subparsers(dest="pi_rollout_command", required=False)

    def common(sp, suppress=False):
        """The options are accepted before and after the subcommand. On a subcommand parser they default to SUPPRESS,
        so a value given before the subcommand (`pi-rollout --json plan`) is not overwritten by the subparser's default."""
        def opt(*names, **kw):
            sp.add_argument(*names, **({**kw, "default": argparse.SUPPRESS} if suppress else kw))

        opt("--machine", action="append", metavar="LABEL", help="herdr saved machine (repeatable; default local)")
        opt("--revision", help="target 40-hex revision")
        opt("--home", help="home holding installed.json and ~/.pi (default: $HOME)")
        opt("--checkout", default=None, help="pi-engineering checkout, default ~/src/pi-engineering (never built in place)")
        opt("--canary", metavar="PANE", help="pane to restart first (default: first idle)")
        opt("--json", action="store_true")
        opt("--stage-script", help="stage-release.py path (default: checkout copy, else installed copy)")
        opt("--state-dir", help="record directory (default: $XDG_STATE_HOME/herdr-engineering/pi-rollout)")
        opt("--topic", default="rollout", help="deploy branch topic: deploy/<date>-<topic>")
        opt("--date", help="YYYY-MM-DD for the branch name (default today)")
        opt("--base", help="base origin/deploy/* branch (default: the one at the installed revision)")
        opt("--worktree-root", default=None, help="default ~/.local/share/worktrees/pi-engineering-rollout")
        opt("--no-push", action="store_true", help="build and verify but do not push")
        opt("--pane", action="append", help="restrict restart to this pane (repeatable)")
        opt("--idle-timeout", type=float, default=600.0, help="seconds to wait for a busy pane (then skipped)")
        opt("--continue", dest="cont", action="store_true", help="send the continue prompt to restarted panes")
        opt("--previous", help="previous revision for canary rollback (restart only)")
        opt("--remote-staged", action="store_true",
                        help="restart: assert the target revision is already staged on every --machine")
        opt("--dry-run", action="store_true")
        opt("--install-integration", action="store_true", help="doctor: run `herdr integration install pi`")

    for name, fn, hlp in (("plan", cmd_plan, "dry run: list panes, revisions and the restart order; changes nothing"),
                          ("build", cmd_build, "deploy/<date>-<topic> from the installed deploy branch + origin/main, verify, push"),
                          ("stage", cmd_stage, "stage --revision via stage-release.py and confirm installed.json/settings"),
                          ("restart", cmd_restart, "restart idle pi panes onto the staged revision, canary first"),
                          ("doctor", cmd_doctor, "report (and optionally install) the herdr pi integration"),
                          ("run", cmd_run, "build, stage, restart (--dry-run = plan)")):
        sp = csub.add_parser(name, help=hlp)
        common(sp, suppress=True)
        sp.set_defaults(func=_wrap(fn))
    common(p)

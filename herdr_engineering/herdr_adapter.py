"""NativeHerdrAdapter — typed boundary over the real Herdr CLI/socket API.

Higher phases depend on this adapter, never on raw terminal scraping. It
normalizes Herdr state without duplicating it and exposes capabilities so the
UI can degrade rather than assume every version/plugin supports every action.

Uses ``herdr api snapshot --json``, ``herdr machine list --json``,
``herdr plugin list --json``, ``herdr integration status`` and the
``--machine`` forwarding primitive. Structured output is parsed when
supported; otherwise the adapter records the raw text behind a capability.
"""
from __future__ import annotations

import json
import subprocess
from dataclasses import asdict, dataclass, field
from typing import Any

from .errors import (
    InvalidError,
    TimeoutError_Engineering,
    UnreachableError,
    UnsupportedError,
)


class NativeDeliveryUnconfirmed(InvalidError):
    """The native invocation ended without proof of delivery or refusal."""


def normalize_party(value: object) -> dict[str, object]:
    """Keep usable identity hints; nullable/new native fields must not poison audit."""
    if not isinstance(value, dict):
        return {}
    result: dict[str, object] = {
        key: item
        for key in ("pane_id", "terminal_id", "agent", "name", "session_id")
        if isinstance(item := value.get(key), str) and 0 < len(item) <= 1000
    }
    session = value.get("agent_session")
    if isinstance(session, dict):
        clean = {
            key: item
            for key in ("source", "agent", "kind", "value")
            if isinstance(item := session.get(key), str) and 0 < len(item) <= 1000
        }
        if len(clean) == 4 and clean["kind"] in {"id", "path"}:
            result["agent_session"] = clean
    return result


def parse_prompt(args: list[str]) -> tuple[list[str], str, str] | None:
    """Recognize only native agent prompt; never reinterpret other commands."""
    i = 0
    routing = {"--session", "--machine", "--remote", "--remote-keybindings"}
    while i < len(args) and args[i].startswith("-"):
        if args[i] in routing:
            if i + 1 >= len(args):
                return None
            i += 2
        elif args[i].split("=", 1)[0] in routing and "=" in args[i]:
            i += 1
        elif args[i] == "--handoff":
            i += 1
        else:
            return None
    if args[i : i + 2] != ["agent", "prompt"]:
        return None
    tail = args[i + 2 :]
    positions: list[str] = []
    literal = False
    while tail:
        value, *tail = tail
        # Native 0.9.1 consumes the text immediately after the target literally,
        # including a leading hyphen. Do not silently bypass capture for it.
        if len(positions) == 1:
            positions.append(value)
        elif value == "--" and not literal:
            literal = True
        elif not literal and value == "--wait":
            continue
        elif not literal and value in {"--until", "--timeout"}:
            if not tail:
                return None
            tail = tail[1:]
        elif not literal and value.startswith(("--until=", "--timeout=")):
            continue
        elif not literal and value.startswith("-"):
            return None
        else:
            positions.append(value)
    if len(positions) != 2:
        return None
    return args[:i], positions[0], positions[1]


def delivery_status(code: int, output: bytes, errors: bytes = b"") -> str:
    """Report transport evidence, not merely the exit status of --wait."""
    refusal = False
    for raw in (output, errors):
        try:
            body = json.loads(raw)
        except (ValueError, UnicodeError):
            continue
        if not isinstance(body, dict):
            continue
        result = body.get("result")
        if (
            body.get("ok") is not False
            and isinstance(result, dict)
            and (
                result.get("type") == "agent_prompted"
                and isinstance(result.get("agent"), dict)
                or body.get("ok") is True
                and result.get("submitted") is True
            )
        ):
            return "delivered"
        error = body.get("error")
        if isinstance(error, dict) and error.get("code") in {
            "agent_not_found",
            "agent_blocked",
            "pane_not_found",
            "invalid_request",
            "unauthorized",
            "permission_denied",
            "agent_not_ready",
        }:
            refusal = True
    if refusal:  # Never infer nondelivery from an exit status alone.
        return "failed"
    return "unknown"


def receipt_recipient(output: bytes) -> dict[str, object]:
    """Recipient from the acknowledged delivery, not a possibly stale preflight."""
    try:
        body = json.loads(output)
        result = body.get("result", {}) if isinstance(body, dict) else {}
        agent = result.get("agent", {}) if isinstance(result, dict) else {}
        if isinstance(agent, dict):
            return normalize_party(agent)
    except (ValueError, UnicodeError):
        pass
    return {}


def confirm_recipient(expected: dict[str, object], delivery: dict[str, object]) -> None:
    """Native 0.9.1 has no atomic expected-conversation prompt selector."""
    actual = receipt_recipient(json.dumps(delivery.get("receipt", {})).encode())
    conversation = expected.get("agent_session")
    terminal = expected.get("terminal_id")
    if (not isinstance(conversation, dict) or not conversation.get("value")
            or not isinstance(terminal, str) or not terminal
            or actual.get("agent_session") != conversation or actual.get("terminal_id") != terminal):
        raise NativeDeliveryUnconfirmed("native recipient changed or could not be confirmed; do not automatically retry",
                                       details={"delivery": delivery})


@dataclass
class Machine:
    id: str
    label: str
    target: str
    session: str | None = None
    enabled: bool = True
    selected: bool = False
    reachable: bool | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "label": self.label, "target": self.target,
                "session": self.session, "enabled": self.enabled,
                "selected": self.selected, "reachable": self.reachable}


@dataclass
class AgentState:
    agent: str
    status: str
    cwd: str | None = None
    pane_id: str | None = None
    tab_id: str | None = None
    workspace_id: str | None = None
    terminal_id: str | None = None
    terminal_title: str | None = None

    agent_session: dict[str, Any] | None = None
    revision: int | None = None
    interactive_ready: bool | None = None
    launch_pending: bool | None = None
    state_change_seq: int | None = None
    machine: str | None = None
    session: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Workspace:
    workspace_id: str
    label: str
    agent_status: str | None = None
    number: int | None = None
    tab_count: int | None = None
    pane_count: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"workspace_id": self.workspace_id, "label": self.label,
                "agent_status": self.agent_status, "number": self.number,
                "tab_count": self.tab_count, "pane_count": self.pane_count}


@dataclass
class HerdrCapabilities:
    version: str = ""
    protocol: int | None = None
    schema_version: int | None = None
    machines: bool = False
    snapshot: bool = False
    plugins: bool = False
    machine_forwarding: bool = False
    worktrees: bool = False
    integration_status: bool = False
    raw: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"version": self.version, "protocol": self.protocol,
                "schema_version": self.schema_version, "machines": self.machines,
                "snapshot": self.snapshot, "plugins": self.plugins,
                "machine_forwarding": self.machine_forwarding,
                "worktrees": self.worktrees,
                "integration_status": self.integration_status}


class NativeHerdrAdapter:
    """Adapter over the real ``herdr`` binary.

    ``runner`` is injectable for tests (recorded fixtures / mocks).
    """

    def __init__(self, herdr_bin: str = "herdr", runner=None) -> None:
        self.herdr_bin = herdr_bin
        self._runner = runner or _SubprocessRunner(herdr_bin)
        self._capabilities: HerdrCapabilities | None = None

    # -- low-level ---------------------------------------------------------
    def _run(self, args: list[str], timeout: int = 30, environment: dict[str, str] | None = None) -> str:
        try:
            if environment and isinstance(self._runner, _SubprocessRunner):
                return self._runner.run(args, timeout=timeout, environment=environment)
            return self._runner.run(args, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise TimeoutError_Engineering("herdr command timed out",
                                           target=" ".join(args))
        except FileNotFoundError:
            raise UnreachableError("herdr binary not found", target=self.herdr_bin)

    def _run_json(self, args: list[str], timeout: int = 30) -> Any:
        out = self._run(args, timeout=timeout).strip()
        try:
            return json.loads(out)
        except json.JSONDecodeError:
            raise InvalidError(f"expected JSON from {args!r}, got: {out[:200]}")

    # -- capabilities ------------------------------------------------------
    def capabilities(self, refresh: bool = False) -> HerdrCapabilities:
        if self._capabilities is not None and not refresh:
            return self._capabilities
        caps = HerdrCapabilities()
        try:
            caps.version = self._run(["--version"]).strip()
        except Exception:
            pass
        try:
            schema = self._run_json(["api", "schema", "--json"])
            caps.protocol = schema.get("protocol")
            caps.schema_version = schema.get("schema_version")
            caps.raw["schema"] = schema
        except Exception:
            pass
        try:
            machines = self._run_json(["machine", "list", "--json"])
            caps.machines = isinstance(machines, list)
        except Exception:
            pass
        try:
            snap = self._run(["api", "snapshot"])
            caps.snapshot = bool(snap.strip())
        except Exception:
            pass
        try:
            plugins = self._run_json(["plugin", "list", "--json"])
            caps.plugins = "plugins" in str(plugins)
        except Exception:
            pass
        try:
            self._run(["integration", "status"])
            caps.integration_status = True
        except Exception:
            pass
        try:
            self._run(["worktree", "list"])
            caps.worktrees = True
        except Exception:
            pass
        caps.machine_forwarding = caps.machines  # --machine requires saved machines
        self._capabilities = caps
        return caps

    # -- machines ----------------------------------------------------------
    def list_machines(self) -> list[Machine]:
        data = self._run_json(["machine", "list", "--json"])
        machines = []
        for item in data if isinstance(data, list) else []:
            machines.append(Machine(
                id=item.get("id", ""),
                label=item.get("label", ""),
                target=item.get("target", item.get("label", "")),
                session=item.get("session"),
                enabled=item.get("enabled", True),
                selected=item.get("selected", False)))
        return machines

    def resolve_machine(self, label_or_id: str) -> Machine | None:
        for m in self.list_machines():
            if m.label == label_or_id or m.id == label_or_id:
                return m
        return None

    def machine_targeted(self, label: str, command: list[str], timeout: int = 60) -> str:
        """Run a command on a saved SSH machine via ``--machine`` forwarding."""
        return self._run(["--machine", label] + command, timeout=timeout)

    def add_machine(self, label: str, ssh_target: str, remote_session: str | None = None,
                    timeout: int = 600) -> str:
        """Attach a new machine via ``herdr machine add`` (the real binary)."""
        args = ["machine", "add", "--label", label, ssh_target]
        if remote_session:
            args += ["--remote-session", remote_session]
        return self._run(args, timeout=timeout)

    # -- snapshot ----------------------------------------------------------
    @staticmethod
    def _routing(machine: str | None, session: str | None) -> list[str]:
        args = []
        for flag, value in (("--machine", machine), ("--session", session)):
            if value is not None:
                if not isinstance(value, str) or not value.strip() or value.startswith("-"):
                    raise InvalidError(f"invalid {flag} routing value")
                args += [flag, value]
        return args

    def snapshot(self, machine: str | None = None,
                 session: str | None = None) -> dict[str, Any]:
        snap = self._run_json(self._routing(machine, session) + ["api", "snapshot"])
        if (not isinstance(snap, dict) or snap.get("ok") is False
                or not isinstance(snap.get("result", {}).get("snapshot"), dict)):
            raise InvalidError("native snapshot unavailable or malformed")
        return snap

    def list_agents(self, machine: str | None = None,
                    session: str | None = None) -> list[AgentState]:
        snap = self.snapshot(machine=machine, session=session)
        inventory = snap["result"]["snapshot"].get("agents")
        if not isinstance(inventory, list):
            raise InvalidError("native snapshot omitted the agent inventory")
        agents = []
        for a in inventory:
            agents.append(AgentState(
                agent=a.get("agent", ""),
                status=a.get("agent_status", "unknown"),
                cwd=a.get("cwd"),
                pane_id=a.get("pane_id"),
                tab_id=a.get("tab_id"),
                workspace_id=a.get("workspace_id"),
                terminal_id=a.get("terminal_id"),
                terminal_title=a.get("terminal_title"),
                agent_session=a.get("agent_session"), revision=a.get("revision"),
                interactive_ready=a.get("interactive_ready"),
                launch_pending=a.get("launch_pending"),
                state_change_seq=a.get("state_change_seq"),
                machine=machine, session=session))
        return agents

    def list_workspaces(self) -> list[Workspace]:
        snap = self.snapshot()
        workspaces = []
        for w in snap.get("result", {}).get("snapshot", {}).get("workspaces", []):
            workspaces.append(Workspace(
                workspace_id=w.get("workspace_id", ""),
                label=w.get("label", ""),
                agent_status=w.get("agent_status"),
                number=w.get("number"),
                tab_count=w.get("tab_count"),
                pane_count=w.get("pane_count")))
        return workspaces

    # -- plugins / integration ----------------------------------------------
    def list_plugins(self) -> list[dict[str, Any]]:
        data = self._run_json(["plugin", "list", "--json"])
        plugins = data.get("result", {}).get("plugins", []) if isinstance(data, dict) else []
        return plugins if isinstance(plugins, list) else []

    def integration_status(self) -> str:
        return self._run(["integration", "status"])

    # -- worktrees ----------------------------------------------------------
    def list_worktrees(self) -> list[dict[str, Any]]:
        try:
            out = self._run(["worktree", "list", "--json"])
            return json.loads(out) if isinstance(out, str) and out.strip() else []
        except Exception:
            raise UnsupportedError("worktree list not supported by this Herdr version")

    def create_worktree(self, path: str, branch: str) -> dict[str, Any]:
        out = self._run(["worktree", "add", path, "-b", branch])
        return {"path": path, "branch": branch, "output": out}

    # -- input ---------------------------------------------------------------
    def send_input(self, target: str, text: str, machine: str | None = None,
                   session: str | None = None, operation_id: str | None = None) -> dict[str, Any]:
        """Submit a native prompt; delivery does not establish mission progress.

        ``session`` selects the named HerdR server, ``target`` selects an agent
        within it. Neither is inferred from a control-plane record ID.
        """
        if not isinstance(target, str) or not target.strip():
            raise InvalidError("an explicit native agent target is required")
        if not isinstance(text, str) or not text.strip():
            raise InvalidError("prompt text is required")
        environment = {"HERDR_COMMUNICATION_OPERATION_ID": operation_id} if operation_id else None
        raw = self._run(self._routing(machine, session)
                        + ["agent", "prompt", target, text], environment=environment)
        status = delivery_status(0, raw.encode())
        if status == "unknown":
            raise NativeDeliveryUnconfirmed("native prompt did not acknowledge delivery")
        if status != "delivered":
            raise InvalidError("native prompt refused delivery")
        result = json.loads(raw)
        return {"status": "delivered", "target": target, "machine": machine,
                "session": session, "mission_progress_verified": False,
                "receipt": result}


class _SubprocessRunner:
    def __init__(self, herdr_bin: str) -> None:
        self.herdr_bin = herdr_bin

    def run(self, args: list[str], timeout: int = 30, environment: dict[str, str] | None = None) -> str:
        import os
        proc = subprocess.run(
            [self.herdr_bin] + args, capture_output=True, text=True, timeout=timeout,
            env={**os.environ, **environment} if environment else None)
        if proc.returncode != 0:
            if parse_prompt(args) is not None:
                status = delivery_status(proc.returncode, proc.stdout.encode(), proc.stderr.encode())
                if status == "delivered":
                    return proc.stdout
                if status == "unknown":
                    raise NativeDeliveryUnconfirmed("native prompt outcome is unconfirmed")
            raise InvalidError(f"herdr {args[0]} failed: {proc.stderr.strip()[:300]}")
        return proc.stdout

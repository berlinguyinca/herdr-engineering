"""The gateway's side of ``session_checkpoints``: who may, about which pane, and how the new tab is made."""
from __future__ import annotations

import asyncio
import contextlib
import json
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Any

from aiohttp import web

from .native_reports import review_changes
from .session_checkpoints import MODES, Checkpoints, Refused, Scope
from .session_publication import Refused as PublicationRefused
from .terminal_gateway_sessions import _session_key

if TYPE_CHECKING:
    from .terminal_gateway import Gateway

_BODY = {"checkpoint_id", "mode", "revision"}
_SCOPE = {"project_id", "milestone_id", "session_id"}  # the app's management scope, unused here


class CheckpointRoutes:
    def __init__(self, gateway: Gateway, unanswered: type[Exception]) -> None:
        self.gateway, self.unanswered = gateway, unanswered  # what a Herdr call raises
        self.checkpoints = Checkpoints(gateway.sessions, gateway.cfg.audit_log.parent / "session-checkpoints", gateway.env)

    def add(self, router: web.UrlDispatcher) -> None:
        router.add_post("/v1/panes/{pane}/review/restore", self.restore)
        router.add_post("/v1/panes/{pane}/review/restore/{operation}/undo", self.undo)

    def features(self) -> tuple[str, ...]:
        return ("restore_v1",) if self.gateway.cfg.checkpoint_restore else ()

    async def _scope(self, request: web.Request) -> Scope:
        """The pane as it is now."""
        panes = (await self.gateway._snapshot()).get("panes", [])
        pane = next((p for p in panes if p.get("pane_id") == request.match_info["pane"]), {})
        key, cwd = _session_key(pane), pane.get("cwd")
        if not key or not cwd:
            raise Refused(409, "This pane has no agent session.")
        path = Path(cwd).resolve()
        roots = [r for r in self.gateway.cfg.review_roots if path.is_relative_to(r)]
        if not roots:
            raise Refused(409, "The pane is not in an approved checkout.")
        root = max(roots, key=lambda r: len(r.parts))
        others = any(p.get("pane_id") != pane.get("pane_id") and p.get("agent_status") == "working" and p.get("cwd")
                     and Path(p["cwd"]).resolve().is_relative_to(root) for p in panes)
        return Scope(request["ident"].user, key, pane, root, others)

    async def _revision(self, scope: Scope) -> str:
        """Of the checkout, the same one the review answered with."""
        cfg, cwd = self.gateway.cfg, Path(scope.pane["cwd"])
        if cfg.publish_roots and (published := await asyncio.to_thread(self.gateway.publication.revision, cwd, scope.key)):
            return published
        return (await asyncio.to_thread(review_changes, cwd, cfg.review_roots, scope.key))["revision"]

    async def view(self, request: web.Request, root: Path, result: dict[str, Any]) -> dict[str, Any]:
        """``result`` of the review with this session's checkpoints, or why it has none; as it is where restore is not
        configured, which the app knows from the missing ``restore_v1``."""
        if not self.gateway.cfg.checkpoint_restore:
            return result
        try:
            scope = await self._scope(request)
        except Refused:
            raise web.HTTPConflict() from None
        if scope.key != result["session_key"] or scope.root != root:
            raise web.HTTPConflict()
        return {**result, **await asyncio.to_thread(self.checkpoints.view, scope)}

    async def _guarded(self, request: web.Request) -> None:
        cfg = self.gateway.cfg
        if request["level"] != "control" or cfg.ssh_host:
            raise web.HTTPForbidden()
        if "Origin" in request.headers:  # as for publishing: no web page changes files, not one of a listed origin either
            raise web.HTTPForbidden()
        if not cfg.checkpoint_restore or not cfg.review_roots:
            raise web.HTTPNotFound()
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType()

    async def _run(self, request: web.Request, action: str, facts: dict[str, Any], work) -> web.Response:
        """One change at a time, between two audit records."""
        gateway = self.gateway

        async def done() -> tuple[int, dict[str, Any]]:
            try:
                scope = await self._scope(request)
                if request.headers.get("X-Herdr-Session") != scope.key:
                    raise Refused(409, "The agent session changed. Nothing was changed.")
                publisher = gateway.publication
                checkout = await asyncio.to_thread(publisher.checkout, Path(scope.pane["cwd"])) if gateway.cfg.publish_roots else None
                with publisher.alone(checkout) if checkout else contextlib.nullcontext():
                    return await work(scope)
            except PublicationRefused as exc:
                return exc.status, {"error": f"{exc.reason[:1].upper()}{exc.reason[1:]}. Nothing was changed."}
            except Refused as exc:
                return exc.status, exc.body
            except (ValueError, OSError, subprocess.SubprocessError):
                return 422, {"error": "Checkout unavailable or diff too large. Nothing was changed."}
            except self.unanswered:
                return 502, {"error": "herdr did not answer on this host. Nothing was changed."}
            finally:
                gateway._reading = None

        if gateway._changes.locked():
            return web.json_response({"error": "Another change is being made. Nothing was changed."}, status=409)
        async with gateway._changes:
            return await gateway._recorded(request, action, facts, done)

    async def restore(self, request: web.Request) -> web.Response:
        await self._guarded(request)
        if (request.content_length or 0) > 4096 or len(raw := await request.read()) > 4096:
            raise web.HTTPRequestEntityTooLarge(max_size=4096, actual_size=request.content_length or 4097)
        try:
            body = json.loads(raw)
            if not isinstance(body, dict) or not _BODY <= set(body) <= _BODY | _SCOPE or body["mode"] not in MODES:
                raise ValueError
            if not all(isinstance(v, str) and 0 < len(v) <= 200 and v.isprintable() for v in body.values()):
                raise ValueError
        except (ValueError, RecursionError):
            raise web.HTTPBadRequest() from None

        async def work(scope: Scope) -> tuple[int, dict[str, Any]]:
            if body["revision"] != await self._revision(scope):
                raise Refused(409, "The checkout changed. Reopen review. Nothing was changed.")

            async def launch(cwd: str, argv: tuple[str, ...]):
                workspace = scope.pane.get("workspace_id")
                made = await self.gateway._herdr("tab", "create", "--workspace", str(workspace), "--cwd", cwd, "--no-focus")
                pane = made.get("root_pane") or {}
                ids = {k: pane.get(k) for k in ("pane_id", "terminal_id", "tab_id", "workspace_id")}
                return ids, await self.gateway._start_agent(str(scope.pane["agent"]), str(ids["pane_id"]), argv)

            return 201, await self.checkpoints.restore(scope, body["checkpoint_id"], body["mode"], launch)

        facts = {"pane": request.match_info["pane"][:64], "checkpoint": body["checkpoint_id"], "mode": body["mode"]}
        return await self._run(request, "session.restore", facts, work)

    async def undo(self, request: web.Request) -> web.Response:
        await self._guarded(request)
        identifier = request.match_info["operation"]

        async def work(scope: Scope) -> tuple[int, dict[str, Any]]:
            return 200, await self.checkpoints.undo(scope, identifier)

        facts = {"pane": request.match_info["pane"][:64], "operation": identifier[:64]}
        return await self._run(request, "session.restore.undo", facts, work)

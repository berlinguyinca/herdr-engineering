"""The gateway's side of ``session_checkpoints``: who may, about which pane, and how the new tab is made."""

from __future__ import annotations

import asyncio
import contextlib
import json
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Any

from aiohttp import web

from . import historical_snapshots as snapshots
from .native_reports import review_changes
from .native_review_records import enrich
from .review_outcomes import Conflict, Outcome
from .session_checkpoints import MODES, Checkpoints, Refused, Scope
from .session_publication import Refused as PublicationRefused
from .terminal_gateway_sessions import _session_key

if TYPE_CHECKING:
    from .terminal_gateway import Gateway

_BODY = {"checkpoint_id", "mode", "revision"}
_SCOPE = {"project_id", "milestone_id", "session_id"}


class CheckpointRoutes:
    def __init__(self, gateway: Gateway, unanswered: type[Exception]) -> None:
        self.gateway, self.unanswered = gateway, unanswered  # what a Herdr call raises
        self.checkpoints = Checkpoints(
            gateway.sessions,
            gateway.cfg.audit_log.parent / "session-checkpoints",
            gateway.env,
            file_snapshots=gateway.cfg.checkpoint_file_snapshots,
        )

    def add(self, router: web.UrlDispatcher) -> None:
        router.add_get("/v1/panes/{pane}/review/outcomes/{request_id}", self.outcome)
        router.add_post("/v1/panes/{pane}/review/restore", self.restore)
        router.add_post("/v1/panes/{pane}/review/restore/{operation}/undo", self.undo)

    def features(self) -> tuple[str, ...]:
        if not self.gateway.cfg.checkpoint_restore:
            return ()
        return (
            ("restore_v1", "file_snapshot_v1")
            if self.gateway.cfg.checkpoint_file_snapshots
            else ("restore_v1",)
        )

    async def _scope(self, request: web.Request) -> Scope:
        """The pane as it is now."""
        panes = (await self.gateway._snapshot()).get("panes", [])
        pane: dict[str, Any] = next(
            (p for p in panes if p.get("pane_id") == request.match_info["pane"]), {}
        )
        key, cwd = _session_key(pane), pane.get("cwd")
        if not key or not cwd:
            raise Refused(409, "This pane has no agent session.")
        path = Path(cwd).resolve()
        roots = [r for r in self.gateway.cfg.review_roots if path.is_relative_to(r)]
        if not roots:
            raise Refused(409, "The pane is not in an approved checkout.")
        root = max(roots, key=lambda r: len(r.parts))
        others = any(
            p.get("pane_id") != pane.get("pane_id")
            and p.get("agent_status") == "working"
            and p.get("cwd")
            and Path(p["cwd"]).resolve().is_relative_to(root)
            for p in panes
        )
        return Scope(request["ident"].user, key, pane, root, others)

    def _receipt(self, scope: Scope, request_id: str) -> Outcome:
        return Outcome(
            self.gateway.cfg.audit_log.parent / "review-outcomes",
            scope.owner,
            scope.root,
            scope.key,
            scope.pane["pane_id"],
            request_id,
        )

    async def outcome(self, request: web.Request) -> web.Response:
        cfg = self.gateway.cfg
        if request["level"] != "control" or cfg.ssh_host or "Origin" in request.headers:
            raise web.HTTPForbidden()
        if not cfg.review_roots:
            raise web.HTTPNotFound()
        try:
            scope = await self._scope(request)
            if not scope.owner or request.headers.get("X-Herdr-Session") != scope.key:
                raise web.HTTPConflict()
            receipt = self._receipt(scope, request.match_info["request_id"])
            result = await asyncio.to_thread(receipt.read)
            current = await self._scope(request)
            if current.key != scope.key or current.root != scope.root:
                raise web.HTTPConflict()
        except Refused:
            raise web.HTTPConflict() from None
        except (OSError, self.unanswered):
            raise web.HTTPServiceUnavailable() from None
        except ValueError:
            raise web.HTTPBadRequest() from None
        return web.json_response(result, headers={"Cache-Control": "no-store"})

    async def tracked(self, scope: Scope, action: str, request_id: str | None, body: dict, work):
        if request_id is None:  # Older clients have no durable receipt.
            return await work()
        # A disconnected caller must not release the process lock while the worker
        # thread is still committing or pushing. Drain it under the gateway change lock.
        task = asyncio.create_task(self._tracked(scope, action, request_id, body, work))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            await asyncio.shield(task)
            raise

    async def _tracked(self, scope: Scope, action: str, request_id: str, body: dict, work):
        try:
            receipt = self._receipt(scope, request_id)
            prior = await asyncio.to_thread(receipt.begin, action, body)
            if prior is not None:
                return prior
        except ValueError:
            return 400, {"error": "A valid request UUID is required."}
        except Conflict as exc:
            return 409, {"error": str(exc)}
        except OSError:
            return 503, {"error": "Could not reserve the request. Nothing was changed."}
        try:
            try:
                status, result = await work()
            except Refused as exc:
                status, result = exc.status, exc.body
            except PublicationRefused as exc:
                status, result = exc.status, {"error": exc.reason}
            try:
                await asyncio.to_thread(receipt.finish, status, result)
            except (OSError, ValueError, Conflict):
                return 503, {"error": "Outcome not recorded. Check the checkout before continuing."}
            return status, result
        finally:
            receipt.close()

    async def _validate_review(self, scope: Scope, body: dict[str, str]) -> None:
        """Check both the reviewed checkout revision and any supplied management identity."""
        cfg, cwd = self.gateway.cfg, Path(scope.pane["cwd"])
        fresh = await asyncio.to_thread(review_changes, cwd, cfg.review_roots, scope.key)
        if cfg.publish_roots:
            published = await asyncio.to_thread(self.gateway.publication.revision, cwd, scope.key)
            if published:
                fresh["revision"] = published
        if body["revision"] != fresh["revision"]:
            raise Refused(409, "The checkout changed. Reopen review. Nothing was changed.")
        if _SCOPE.intersection(body):
            scoped = await asyncio.to_thread(
                enrich, fresh, cfg.review_records, scope.owner, scope.root
            )
            if any(body.get(k) != scoped.get(k) for k in _SCOPE):
                raise Refused(409, "The project changed. Reopen review. Nothing was changed.")

    async def view(
        self, request: web.Request, root: Path, result: dict[str, Any]
    ) -> dict[str, Any]:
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
        if (
            "Origin" in request.headers
        ):  # as for publishing: no web page changes files, not one of a listed origin either
            raise web.HTTPForbidden()
        if not cfg.checkpoint_restore or not cfg.review_roots:
            raise web.HTTPNotFound()
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType()

    async def _run(
        self,
        request: web.Request,
        action: str,
        facts: dict[str, Any],
        work,
        request_id: str | None,
        body: dict,
    ) -> web.Response:
        """One change at a time, between two audit records."""
        gateway = self.gateway

        async def done() -> tuple[int, dict[str, Any]]:
            try:
                scope = await self._scope(request)
                if request.headers.get("X-Herdr-Session") != scope.key:
                    raise Refused(409, "The agent session changed. Nothing was changed.")
                publisher = gateway.publication
                checkout = (
                    await asyncio.to_thread(publisher.checkout, Path(scope.pane["cwd"]))
                    if gateway.cfg.publish_roots
                    else None
                )
                with publisher.alone(checkout) if checkout else contextlib.nullcontext():
                    return await self.tracked(
                        scope, action.split(".")[-1], request_id, body, lambda: work(scope)
                    )
            except PublicationRefused as exc:
                return exc.status, {
                    "error": f"{exc.reason[:1].upper()}{exc.reason[1:]}. Nothing was changed."
                }
            except Refused as exc:
                return exc.status, exc.body
            except (ValueError, OSError, subprocess.SubprocessError):
                return 422, {
                    "error": "Checkout unavailable or diff too large. Nothing was changed."
                }
            except self.unanswered:
                return 502, {"error": "herdr did not answer on this host. Nothing was changed."}
            finally:
                gateway._reading = None

        if gateway._changes.locked():
            return web.json_response(
                {"error": "Another change is being made. Nothing was changed."}, status=409
            )
        async with gateway._changes:
            return await gateway._recorded(request, action, facts, done)

    async def restore(self, request: web.Request) -> web.Response:
        await self._guarded(request)
        if (request.content_length or 0) > 4096 or len(raw := await request.read()) > 4096:
            raise web.HTTPRequestEntityTooLarge(
                max_size=4096, actual_size=request.content_length or 4097
            )
        try:
            body = json.loads(raw)
            if isinstance(body, dict) and body.get("mode") == snapshots.MODE:
                if not self.gateway.cfg.checkpoint_file_snapshots:
                    raise web.HTTPNotFound()
                if body.pop("confirmed", None) is not True or not body.get("request_id"):
                    raise ValueError
            if (
                not isinstance(body, dict)
                or not _BODY <= set(body) <= _BODY | _SCOPE | {"request_id"}
                or body["mode"] not in MODES
            ):
                raise ValueError
            if not all(
                isinstance(v, str) and 0 < len(v) <= 200 and v.isprintable() for v in body.values()
            ):
                raise ValueError
        except (ValueError, RecursionError):
            raise web.HTTPBadRequest() from None

        async def work(scope: Scope) -> tuple[int, dict[str, Any]]:
            await self._validate_review(scope, body)
            current = await self._scope(request)
            if (
                current.key != scope.key
                or current.root != scope.root
                or any(
                    scope.pane.get(k) != current.pane.get(k)
                    for k in ("workspace_id", "tab_id", "terminal_id", "cwd")
                )
            ):
                raise Refused(409, "The pane changed. Reopen review. Nothing was changed.")
            scope = current

            async def launch(cwd: str, argv: tuple[str, ...]):
                workspace = scope.pane.get("workspace_id")
                made = await self.gateway._herdr(
                    "tab", "create", "--workspace", str(workspace), "--cwd", cwd, "--no-focus"
                )
                pane = made.get("root_pane") or {}
                ids = {k: pane.get(k) for k in ("pane_id", "terminal_id", "tab_id", "workspace_id")}
                return ids, await self.gateway._start_agent(
                    str(scope.pane["agent"]), str(ids["pane_id"]), argv
                )

            return 201, await self.checkpoints.restore(
                scope, body["checkpoint_id"], body["mode"], launch
            )

        facts = {
            "pane": request.match_info["pane"][:64],
            "checkpoint": body["checkpoint_id"],
            "mode": body["mode"],
        }
        return await self._run(
            request, "session.restore", facts, work, body.get("request_id"), body
        )

    async def undo(self, request: web.Request) -> web.Response:
        await self._guarded(request)
        identifier = request.match_info["operation"]
        if self.gateway.cfg.checkpoint_file_snapshots and not request.headers.get(
            "X-Herdr-Request-ID"
        ):
            raise web.HTTPBadRequest()

        async def work(scope: Scope) -> tuple[int, dict[str, Any]]:
            return 200, await self.checkpoints.undo(scope, identifier)

        facts = {"pane": request.match_info["pane"][:64], "operation": identifier[:64]}
        return await self._run(
            request,
            "session.restore.undo",
            facts,
            work,
            request.headers.get("X-Herdr-Request-ID"),
            facts,
        )

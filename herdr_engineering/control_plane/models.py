"""Session and service stores (Spec §19, §26-27, §45)."""

from __future__ import annotations

from typing import Any

from . import ids


class _Base:
    def __init__(self, conn: Any):
        self._conn = conn


_SESSION_FIELDS = """session_id,title,purpose,agent_role,model,host_id,status,stage,started_at,
    last_activity,ended_at,cwd,branch,pid,cmdline,summary,attach"""
_SERVICE_FIELDS = """service_id,service_name,route,backend,port,host_id,owner,started_by,session_id,
    workspace_id,repository,worktree,branch,purpose,health,started_at,last_seen,stopped_at,runtime,
    CASE WHEN stopped_at IS NULL THEN 'active' ELSE 'stopped' END AS status"""


class SessionStore(_Base):
    async def create(self, *, title=None, agent_role=None, model=None, host_id=None) -> str:
        sid = ids.new_id("session")
        await self._conn.execute(
            "INSERT INTO sessions (session_id, title, agent_role, "
            " model, host_id) VALUES ($1,$2,$3,$4,$5)",
            sid,
            title,
            agent_role,
            model,
            host_id,
        )
        return sid

    async def get(self, session_id: str) -> dict | None:
        return await self._conn.fetchrow(
            f"SELECT {_SESSION_FIELDS} FROM sessions WHERE session_id=$1", session_id
        )

    async def list(self, status: str | None = None) -> list[dict]:
        if status is None:
            return await self._conn.fetch(f"SELECT {_SESSION_FIELDS} FROM sessions")
        return await self._conn.fetch(
            f"SELECT {_SESSION_FIELDS} FROM sessions WHERE status=$1", status
        )

    async def touch(self, session_id: str) -> None:
        await self._conn.execute(
            "UPDATE sessions SET last_activity=now() WHERE session_id=$1", session_id
        )


class ServiceStore(_Base):
    async def register(
        self,
        *,
        service_name: str,
        host_id: str,
        port: int,
        route=None,
        session_id=None,
        owner=None,
        purpose=None,
    ) -> str:
        svcid = ids.new_id("service")
        await self._conn.execute(
            "INSERT INTO services (service_id, service_name, route, port, host_id, "
            " session_id, owner, purpose) "
            "VALUES ($1,$2,$3,$4,$5,$6,$7,$8)",
            svcid,
            service_name,
            route,
            port,
            host_id,
            session_id,
            owner,
            purpose,
        )
        return svcid

    async def get(self, service_id: str) -> dict | None:
        return await self._conn.fetchrow(
            f"SELECT {_SERVICE_FIELDS} FROM services WHERE service_id=$1", service_id
        )

    async def list(self, host_id=None, *, session_id=None) -> list[dict]:
        return await self._conn.fetch(
            f"SELECT {_SERVICE_FIELDS} FROM services WHERE ($1::text IS NULL OR host_id=$1) "
            "AND ($2::text IS NULL OR session_id=$2)",
            host_id,
            session_id,
        )

    async def update_health(self, service_id: str, health: str) -> None:
        await self._conn.execute(
            "UPDATE services SET health=$1, last_seen=now() WHERE service_id=$2", health, service_id
        )

    async def mark_stopped(self, service_id: str) -> None:
        await self._conn.execute(
            "UPDATE services SET stopped_at=COALESCE(stopped_at,now()) WHERE service_id=$1",
            service_id,
        )

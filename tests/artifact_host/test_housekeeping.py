"""The host's background housekeeping over real Postgres and real files; ``now`` is a parameter, never patched."""

from __future__ import annotations

import asyncio
import io
import json
import os
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import asyncpg

from herdr_artifact_host.blobs import BlobStore
from herdr_artifact_host.cognito import SyncedDirectory
from herdr_artifact_host.db import LOCK_NS_BLOB, LOCK_NS_HOUSEKEEPING, create_pool
from herdr_artifact_host.housekeeping import (
    Housekeeper,
    SweepReport,
    run_to_completion,
)
from herdr_artifact_host.library import LibraryStore
from herdr_artifact_host.member_api import MemberLimits, MemberService
from herdr_artifact_host.public_server import PublicServer
from tests.artifact_host.seed import running_host

GROUP = "local.dev"
HOUR = timedelta(hours=1)


def _write_directory(
    sync: Path, listed: list[str], *, disabled: list[str] | None = None, age: float = 0.0
) -> None:
    sync.mkdir(parents=True, exist_ok=True)
    doc: dict[str, object] = {"updated": time.time() - age, "groups": {GROUP: listed}}
    if disabled is not None:
        doc["disabled"] = disabled
    (sync / "members.json").write_text(json.dumps(doc))


class Env:
    def __init__(self, pool: asyncpg.Pool, tmp: Path) -> None:
        self.pool, self.tmp = pool, tmp
        self.sync = tmp / "sync"
        self.blobs = BlobStore(tmp / "blobs")
        self.service = MemberService(pool, self.blobs, LibraryStore(pool), MemberLimits(), None)
        self.keeper = Housekeeper(
            pool,
            self.blobs,
            self.service,
            SyncedDirectory(str(self.sync), GROUP).snapshot,
            group=GROUP,
        )

    async def share(
        self,
        owner: str,
        *,
        state: str = "live",
        expires: datetime | None = None,
        seen: bool = True,
    ) -> str:
        if seen:
            await self.pool.execute(
                "INSERT INTO member_usage (member_id) VALUES ($1) ON CONFLICT DO NOTHING", owner
            )
        n = os.urandom(6).hex()
        aid, vid, sid = f"artifact_{n}", f"version_{n}", f"share_{n}"
        await self.pool.execute(
            "INSERT INTO artifacts (artifact_id, owner, created_by) VALUES ($1,$2,$2)", aid, owner
        )
        await self.pool.execute(
            "INSERT INTO artifact_versions (version_id, artifact_id, version_number) VALUES ($1,$2,1)",
            vid,
            aid,
        )
        await self.pool.execute(
            "INSERT INTO shares (share_id, artifact_id, version_id, audience, token_hash, state, entry, "
            "expires_at, created_by) VALUES ($1,$2,$3,'public',$4,$5,'index.html',$6,$7)",
            sid,
            aid,
            vid,
            os.urandom(32).hex(),
            state,
            expires,
            owner,
        )
        return sid

    async def state(self, share_id: str) -> str:
        return str(await self.pool.fetchval("SELECT state FROM shares WHERE share_id=$1", share_id))

    async def token(self, member: str) -> None:
        await self.pool.execute(
            "INSERT INTO agent_tokens (digest, member_id) VALUES ($1,$2)",
            os.urandom(32).hex(),
            member,
        )

    async def active_tokens(self, member: str) -> int:
        return int(
            await self.pool.fetchval(
                "SELECT count(*) FROM agent_tokens WHERE member_id=$1 AND revoked_at IS NULL",
                member,
            )
        )

    def blob(self, data: bytes, *, age: timedelta = timedelta(0)) -> str:
        sha = self.blobs.put(io.BytesIO(data))
        if age:
            past = time.time() - age.total_seconds()
            os.utime(self.blobs._path(sha), (past, past))
        return sha


def run(dsn: str, tmp: Path, body: Callable[[Env], Awaitable[None]]) -> None:
    async def go() -> None:
        pool = await create_pool(dsn)
        try:
            await body(Env(pool, tmp))
        finally:
            await pool.close()

    asyncio.run(go())


def utc() -> datetime:
    return datetime.now(UTC)


def test_an_expired_share_is_recorded_once_and_a_live_one_is_left(migrated_dsn, tmp_path) -> None:
    async def body(env: Env) -> None:
        now = utc()
        soon = await env.share("alice", expires=now + HOUR)
        never = await env.share("alice", expires=None)
        assert (await env.keeper.run_once(now)).shares_expired == 0
        report = await env.keeper.run_once(now + 2 * HOUR)
        assert report.shares_expired == 1 and report.failed == ()
        events = await env.pool.fetch(
            "SELECT share_id, kind FROM share_events WHERE kind='expired'"
        )
        assert [r["share_id"] for r in events] == [soon]
        assert (
            await env.state(never) == "live" and await env.state(soon) == "live"
        )  # nothing deleted
        assert (await env.keeper.run_once(now + 3 * HOUR)).shares_expired == 0

    run(migrated_dsn, tmp_path, body)


def test_a_removed_members_shares_revoke_only_after_the_grace(migrated_dsn, tmp_path) -> None:
    async def body(env: Env) -> None:
        now = utc()
        gone, stays = await env.share("alice"), await env.share("bob")
        await env.token("alice")
        _write_directory(env.sync, ["bob", "carol"])
        first = await env.keeper.run_once(now)  # first sighting starts the clock
        assert first.shares_revoked == 0 and await env.state(gone) == "live"
        assert (await env.keeper.run_once(now + timedelta(seconds=3599))).shares_revoked == 0
        assert await env.active_tokens("alice") == 1
        later = await env.keeper.run_once(now + timedelta(seconds=3601))
        assert later.shares_revoked == 1 and later.tokens_revoked == 1
        assert await env.state(gone) == "revoked" and await env.state(stays) == "live"
        assert await env.active_tokens("alice") == 0
        assert (await env.keeper.run_once(now + 2 * HOUR)).shares_revoked == 0

    run(migrated_dsn, tmp_path, body)


def test_a_member_listed_again_restarts_the_grace(migrated_dsn, tmp_path) -> None:
    async def body(env: Env) -> None:
        now = utc()
        sid = await env.share("alice")
        _write_directory(env.sync, ["bob"])
        await env.keeper.run_once(now)
        _write_directory(env.sync, ["alice", "bob"])
        await env.keeper.run_once(now + timedelta(minutes=30))
        _write_directory(env.sync, ["bob"])
        await env.keeper.run_once(now + timedelta(minutes=50))
        assert (
            await env.keeper.run_once(now + timedelta(seconds=4000))
        ).shares_revoked == 0  # only 11 minutes since
        assert await env.state(sid) == "live"

    run(migrated_dsn, tmp_path, body)


def test_a_disabled_account_revokes_at_any_age(migrated_dsn, tmp_path) -> None:
    async def body(env: Env) -> None:
        now = utc()
        sid, other = await env.share("alice"), await env.share("bob")
        await env.token("alice")
        _write_directory(
            env.sync, ["alice", "bob"], disabled=["alice"]
        )  # still listed, but disabled
        report = await env.keeper.run_once(now)
        assert report.shares_revoked == 1 and report.tokens_revoked == 1
        assert await env.state(sid) == "revoked" and await env.state(other) == "live"

    run(migrated_dsn, tmp_path, body)


def test_a_stale_or_missing_or_empty_directory_revokes_nothing(migrated_dsn, tmp_path) -> None:
    async def body(env: Env) -> None:
        now = utc()
        sid = await env.share("alice")
        await env.token("alice")
        for setup in (
            lambda: None,  # no file at all
            lambda: _write_directory(env.sync, ["bob"], disabled=["alice"], age=1000),  # stale
            lambda: (env.sync / "members.json").write_text("{not json"),
            lambda: _write_directory(env.sync, []),  # fresh but empty: a failed sync
        ):
            setup()
            for later in (now, now + 5 * HOUR, now + 30 * HOUR):
                report = await env.keeper.run_once(later)
                assert report.shares_revoked == 0 and report.tokens_revoked == 0
        assert await env.state(sid) == "live" and await env.active_tokens("alice") == 1

    run(migrated_dsn, tmp_path, body)


def test_sharing_switched_off_revokes_without_a_directory(migrated_dsn, tmp_path) -> None:
    async def body(env: Env) -> None:
        sid = await env.share("alice")
        await env.pool.execute(
            "INSERT INTO member_usage (member_id, sharing_disabled) VALUES ('alice', true) "
            "ON CONFLICT (member_id) DO UPDATE SET sharing_disabled=true"
        )
        assert (await env.keeper.run_once(utc())).shares_revoked == 1
        assert await env.state(sid) == "revoked"

    run(migrated_dsn, tmp_path, body)


def test_stale_group_claims_are_forgotten_after_the_ttl(migrated_dsn, tmp_path) -> None:
    async def body(env: Env) -> None:
        now = utc()
        await env.pool.execute(
            "INSERT INTO member_usage (member_id, email, groups, last_used_at) VALUES "
            "('old','o@x.org','{staff}',$1), ('new','n@x.org','{staff}',$2)",
            now - timedelta(hours=30),
            now - timedelta(hours=1),
        )
        report = await env.keeper.run_once(now)
        assert report.groups_cleared == 1
        rows = {
            r["member_id"]: list(r["groups"])
            for r in await env.pool.fetch("SELECT * FROM member_usage")
        }
        assert rows["old"] == [] and rows["new"] == ["staff"]
        assert (await env.keeper.run_once(now)).groups_cleared == 0

    run(migrated_dsn, tmp_path, body)


def test_old_staging_is_removed_and_fresh_staging_kept(migrated_dsn, tmp_path) -> None:
    async def body(env: Env) -> None:
        up = env.blobs.tmp_dir / "up"
        old, fresh = up / "m1" / "a1" / "u_old", up / "m1" / "a1" / "u_new"
        for folder in (old, fresh):
            folder.mkdir(parents=True)
            (folder / "0000000").write_bytes(b"x")
        past = time.time() - 3 * 24 * 3600
        os.utime(old / "0000000", (past, past))
        os.utime(old, (past, past))
        report = await env.keeper.run_once(utc())
        assert report.staging_removed == 1
        assert not old.exists() and fresh.is_dir()
        assert (await env.keeper.run_once(utc())).staging_removed == 0

    run(migrated_dsn, tmp_path, body)


def test_revoked_tokens_older_than_90_days_are_pruned(migrated_dsn, tmp_path) -> None:
    async def body(env: Env) -> None:
        await env.pool.execute(
            "INSERT INTO agent_tokens (digest, member_id, revoked_at) VALUES ($1,'a', now() - interval '100 days'),"
            " ($2,'a', now() - interval '1 day')",
            "a" * 64,
            "b" * 64,
        )
        assert (await env.keeper.run_once(utc())).tokens_pruned == 1
        assert (await env.keeper.run_once(utc())).tokens_pruned == 0

    run(migrated_dsn, tmp_path, body)


def test_orphan_blobs_past_grace_go_and_referenced_or_busy_ones_stay(
    migrated_dsn, tmp_path
) -> None:
    async def body(env: Env) -> None:
        orphan = env.blob(b"orphan", age=2 * HOUR)
        young = env.blob(b"young", age=timedelta(minutes=5))
        kept = env.blob(b"referenced", age=2 * HOUR)
        busy = env.blob(b"being published", age=2 * HOUR)
        await env.pool.execute(
            "INSERT INTO artifact_blobs (sha256, size_bytes) VALUES ($1, 10)", kept
        )
        async with env.pool.acquire() as holder:
            await holder.execute("SELECT pg_advisory_lock($1, hashtext($2))", LOCK_NS_BLOB, busy)
            try:
                report = await env.keeper.run_once(utc())
            finally:
                await holder.execute("SELECT pg_advisory_unlock_all()")
        assert report.blobs_removed == 1
        assert not env.blobs.exists(orphan)
        assert env.blobs.exists(young) and env.blobs.exists(kept) and env.blobs.exists(busy)
        again = await env.keeper.run_once(
            utc(), force_blob_gc=True
        )  # lock released: the (still unreferenced) blob goes now
        assert again.blobs_removed == 1 and not env.blobs.exists(busy)
        assert (await env.keeper.run_once(utc(), force_blob_gc=True)).blobs_removed == 0

    run(migrated_dsn, tmp_path, body)


def test_a_blob_whose_row_appears_under_the_lock_is_kept(migrated_dsn, tmp_path) -> None:
    async def body(env: Env) -> None:
        sha = env.blob(b"racing publish", age=2 * HOUR)
        await env.pool.execute(
            "INSERT INTO artifact_blobs (sha256, size_bytes) VALUES ($1, 1)", sha
        )
        assert (await env.keeper.run_once(utc())).blobs_removed == 0 and env.blobs.exists(sha)

    run(migrated_dsn, tmp_path, body)


def test_a_blob_named_by_a_version_manifest_is_kept(migrated_dsn, tmp_path) -> None:
    async def body(env: Env) -> None:
        sha = env.blob(b"in a manifest", age=2 * HOUR)
        await env.pool.execute("INSERT INTO artifacts (artifact_id, owner) VALUES ('a1','alice')")
        await env.pool.execute(
            "INSERT INTO artifact_versions (version_id, artifact_id, version_number, output_manifest) "
            "VALUES ('v1','a1',1,$1::jsonb)",
            json.dumps([{"name": "i.html", "sha256": sha, "size_bytes": 1}]),
        )
        assert (await env.keeper.run_once(utc())).blobs_removed == 0 and env.blobs.exists(sha)

    run(migrated_dsn, tmp_path, body)


def test_usage_drift_is_reported_and_fixed(migrated_dsn, tmp_path) -> None:
    async def body(env: Env) -> None:
        await env.pool.execute(
            "INSERT INTO artifacts (artifact_id, owner, size_bytes, lifecycle) VALUES "
            "('a1','alice',100,'active'), ('a2','alice',50,'active'), ('a3','alice',999,'retracted'),"
            "('a4','bob',10,'active')"
        )
        await env.pool.execute(
            "INSERT INTO member_usage (member_id, bytes_used) VALUES ('alice', 7), ('bob', 10), ('ghost', 5)"
        )
        report = await env.keeper.run_once(utc())
        assert report.usage_corrected == 2  # alice (7 -> 150) and ghost (5 -> 0)
        used = {
            r["member_id"]: r["bytes_used"]
            for r in await env.pool.fetch("SELECT * FROM member_usage")
        }
        assert used == {"alice": 150, "bob": 10, "ghost": 0}
        assert (await env.keeper.run_once(utc())).usage_corrected == 0

    run(migrated_dsn, tmp_path, body)


def test_one_failing_duty_does_not_stop_the_others(migrated_dsn, tmp_path) -> None:
    async def body(env: Env) -> None:
        now = utc()
        sid = await env.share("alice", expires=now + HOUR)
        orphan = env.blob(b"orphan", age=2 * HOUR)
        await env.pool.execute("DROP TABLE agent_tokens")  # a real failure in the token duty only
        report = await env.keeper.run_once(now + 2 * HOUR)
        assert "agent_tokens" in report.failed
        assert report.shares_expired == 1 and report.blobs_removed == 1
        assert not env.blobs.exists(orphan) and sid

    run(migrated_dsn, tmp_path, body)


def test_the_report_is_a_frozen_value() -> None:
    report = SweepReport()
    assert report.shares_revoked == 0 and report.failed == ()
    try:
        report.shares_revoked = 1  # type: ignore[misc]
    except AttributeError:
        pass
    else:
        raise AssertionError("SweepReport must be frozen")


def test_run_forever_starts_and_stops_with_the_public_server(migrated_dsn, tmp_path) -> None:
    async def go() -> None:
        pool = await create_pool(migrated_dsn)
        try:
            env = Env(pool, tmp_path)
            sid = await env.share("alice", expires=utc() - HOUR)
            from herdr_artifact_host.public_server import build_app
            from herdr_artifact_host.share_http import DEFAULT_STATIC_DIR
            from tests.artifact_host.seed import default_config, make_sync_dir

            sync = make_sync_dir(tmp_path / "sync2")
            app = build_app(
                default_config(DEFAULT_STATIC_DIR, sync), pool, env.blobs, LibraryStore(pool)
            )
            keeper = Housekeeper(
                pool,
                env.blobs,
                env.service,
                SyncedDirectory(str(sync), GROUP).snapshot,
                group=GROUP,
            )
            server = PublicServer(app, housekeeper=keeper, housekeeping_interval=0.05)
            await server.start()
            try:
                assert server.housekeeping_running
                for _ in range(100):
                    if await pool.fetchval(
                        "SELECT 1 FROM share_events WHERE share_id=$1 AND kind='expired'", sid
                    ):
                        break
                    await asyncio.sleep(0.05)
                else:
                    raise AssertionError("the loop never swept")
            finally:
                await server.stop()
            assert not server.housekeeping_running
            await server.stop()  # idempotent
        finally:
            await pool.close()

    asyncio.run(go())


def test_run_forever_survives_a_failing_pass_and_cancels_cleanly(migrated_dsn, tmp_path) -> None:
    async def body(env: Env) -> None:
        await env.pool.execute("DROP TABLE agent_tokens")
        task = asyncio.create_task(env.keeper.run_forever(interval=0.01))
        await asyncio.sleep(0.15)
        assert not task.done()
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        assert task.cancelled() or task.done()

    run(migrated_dsn, tmp_path, body)


def test_the_default_server_wiring_builds_a_housekeeper(migrated_dsn, tmp_path) -> None:
    with running_host(migrated_dsn, tmp_path) as host:
        assert host.server is not None and host.server.housekeeping_running


# ---------------------------------------------------------------- fix round 1


def test_only_bare_member_ids_the_host_has_seen_can_be_removed(migrated_dsn, tmp_path) -> None:
    async def body(env: Env) -> None:
        now = utc()
        keep = [
            await env.share("member:bob", seen=False),  # control-plane principal shape
            await env.share("agent:ag_1", seen=True),  # even with a usage row: not a bare member id
            await env.share("ci-key:7", seen=True),
            await env.share(
                "legacy_import", seen=False
            ),  # bare, but the host never saw this member
        ]
        gone = await env.share("alice")  # seen and missing from the listing
        _write_directory(env.sync, ["zed"])
        await env.keeper.run_once(now)
        report = await env.keeper.run_once(now + 2 * HOUR)
        assert report.shares_revoked == 1 and await env.state(gone) == "revoked"
        assert [await env.state(s) for s in keep] == ["live"] * 4

    run(migrated_dsn, tmp_path, body)


def test_the_real_sync_script_output_drives_disabled_revocation(migrated_dsn, tmp_path) -> None:
    import re
    import subprocess
    import sys

    script = (Path(__file__).parents[2] / "deploy/control-plane/collab-sync.sh").read_text()
    match = re.search(r"python3 - ([^\n]*members\.json[^\n]*) <<'PY'\n(.*?)\nPY\n", script, re.S)
    assert match is not None and "disabled" in match.group(2)
    work = tmp_path / "script"
    work.mkdir()
    (work / "users.json").write_text(json.dumps(["alice", "bob", "carol"]))
    (work / "disabled.json").write_text(json.dumps(["alice"]))
    argv = {
        "$tmp/users.json": str(work / "users.json"),
        "$tmp/members.json": str(work / "members.json"),
        "$GROUP": GROUP,
        "$tmp/disabled.json": str(work / "disabled.json"),
    }
    words = [argv[w.strip('"')] for w in match.group(1).split()]
    subprocess.run([sys.executable, "-", *words], input=match.group(2), text=True, check=True)
    doc = json.loads((work / "members.json").read_text())
    assert doc["groups"] == {GROUP: ["alice", "bob", "carol"]} and doc["disabled"] == ["alice"]
    snap = SyncedDirectory(str(work), GROUP).snapshot()
    assert snap.members == {"alice", "bob", "carol"} and snap.disabled == {"alice"}
    assert SyncedDirectory(str(work), GROUP).groups("bob") == [
        GROUP
    ]  # existing consumers unaffected

    async def body(env: Env) -> None:
        sid, other = await env.share("alice"), await env.share("bob")
        env.sync.mkdir(parents=True, exist_ok=True)
        (env.sync / "members.json").write_text((work / "members.json").read_text())
        report = await env.keeper.run_once(utc())
        assert report.shares_revoked == 1
        assert await env.state(sid) == "revoked" and await env.state(other) == "live"

    run(migrated_dsn, tmp_path, body)


def test_blob_gc_runs_on_its_own_slower_cadence(migrated_dsn, tmp_path) -> None:
    async def body(env: Env) -> None:
        now = utc()
        assert env.keeper.config.blob_gc_every == 900
        first = env.blob(b"first", age=2 * HOUR)
        assert (await env.keeper.run_once(now)).blobs_removed == 1 and not env.blobs.exists(first)
        second = env.blob(b"second", age=2 * HOUR)
        assert (await env.keeper.run_once(now + timedelta(minutes=1))).blobs_removed == 0
        assert env.blobs.exists(second)
        assert (await env.keeper.run_once(now + timedelta(minutes=14))).blobs_removed == 0
        assert (await env.keeper.run_once(now + timedelta(minutes=16))).blobs_removed == 1
        third = env.blob(b"third", age=2 * HOUR)
        assert (
            await env.keeper.run_once(now + timedelta(minutes=17), force_blob_gc=True)
        ).blobs_removed == 1
        assert not env.blobs.exists(third)

    run(migrated_dsn, tmp_path, body)


def test_collect_rechecks_the_ledger_under_the_lock(migrated_dsn, tmp_path) -> None:
    """A publish that commits its row after the listing but before the lock: _collect itself must keep the blob."""

    async def body(env: Env) -> None:
        cutoff = time.time() - 3600
        control = env.blob(b"nobody published this", age=2 * HOUR)
        assert (
            await env.keeper._collect(control, cutoff) is True
        )  # the same call does delete an orphan
        sha = env.blob(b"published meanwhile", age=2 * HOUR)
        await env.pool.execute(
            "INSERT INTO artifact_blobs (sha256, size_bytes) VALUES ($1, 1)", sha
        )
        assert await env.keeper._collect(sha, cutoff) is False and env.blobs.exists(sha)

    run(migrated_dsn, tmp_path, body)


def test_collect_rechecks_manifests_under_the_lock(migrated_dsn, tmp_path) -> None:
    async def body(env: Env) -> None:
        sha = env.blob(b"manifest meanwhile", age=2 * HOUR)
        await env.pool.execute("INSERT INTO artifacts (artifact_id, owner) VALUES ('a1','alice')")
        await env.pool.execute(
            "INSERT INTO artifact_versions (version_id, artifact_id, version_number, output_manifest) "
            "VALUES ('v1','a1',1,$1::jsonb)",
            json.dumps([{"name": "i.html", "sha256": sha, "size_bytes": 1}]),
        )
        assert await env.keeper._collect(sha, time.time() - 3600) is False
        assert env.blobs.exists(sha)

    run(migrated_dsn, tmp_path, body)


def test_collect_keeps_a_blob_rewritten_after_it_was_listed(migrated_dsn, tmp_path) -> None:
    async def body(env: Env) -> None:
        sha = env.blob(b"listed old", age=2 * HOUR)
        cutoff = time.time() - 3600
        old = [s for s, m in env.blobs.iter_blobs() if m < cutoff]
        assert old == [sha]
        os.utime(env.blobs._path(sha))  # a publish re-wrote the same content after the listing
        assert await env.keeper._collect(sha, cutoff) is False and env.blobs.exists(sha)

    run(migrated_dsn, tmp_path, body)


def test_a_share_expiry_is_recorded_once_per_expiry_even_when_extended(
    migrated_dsn, tmp_path
) -> None:
    async def body(env: Env) -> None:
        now = utc()
        sid = await env.share("alice", expires=now + HOUR)
        assert (await env.keeper.run_once(now + 2 * HOUR)).shares_expired == 1
        await env.pool.execute(
            "UPDATE shares SET expires_at=$2 WHERE share_id=$1", sid, now + 5 * HOUR
        )
        assert (await env.keeper.run_once(now + 3 * HOUR)).shares_expired == 0
        assert (
            await env.keeper.run_once(now + 6 * HOUR)
        ).shares_expired == 1  # a new expiry, a new event
        assert (await env.keeper.run_once(now + 7 * HOUR)).shares_expired == 0
        count = await env.pool.fetchval("SELECT count(*) FROM share_events WHERE kind='expired'")
        assert count == 2

    run(migrated_dsn, tmp_path, body)


def test_expiry_does_not_rescan_the_distant_past(migrated_dsn, tmp_path) -> None:
    async def body(env: Env) -> None:
        now = utc()
        await env.share("alice", expires=now - timedelta(days=8))
        recent = await env.share("alice", expires=now - timedelta(days=6))
        assert (await env.keeper.run_once(now)).shares_expired == 1
        row = await env.pool.fetchval("SELECT share_id FROM share_events WHERE kind='expired'")
        assert row == recent

    run(migrated_dsn, tmp_path, body)


def test_only_one_replica_sweeps_at_a_time(migrated_dsn, tmp_path) -> None:
    async def body(env: Env) -> None:
        now = utc()
        await env.share("alice", expires=now - HOUR)
        async with env.pool.acquire() as holder:
            await holder.execute(
                "SELECT pg_advisory_lock($1, hashtext('sweep'))", LOCK_NS_HOUSEKEEPING
            )
            try:
                report = await env.keeper.run_once(now)
            finally:
                await holder.execute("SELECT pg_advisory_unlock_all()")
        assert report.skipped and report.shares_expired == 0
        report = await env.keeper.run_once(
            now
        )  # the lock was released (and run_once releases its own)
        assert not report.skipped and report.shares_expired == 1
        assert not (await env.keeper.run_once(now)).skipped

    run(migrated_dsn, tmp_path, body)


def test_a_pass_that_changed_something_logs_counts_only(migrated_dsn, tmp_path, caplog) -> None:
    async def body(env: Env) -> None:
        now = utc()
        await env.share("alice-secret-name", expires=now - HOUR)
        with caplog.at_level("INFO", logger="herdr_artifact_host.housekeeping"):
            await env.keeper.run_once(now)
            quiet = len(caplog.records)
            await env.keeper.run_once(now)  # nothing changed: no line
            assert len(caplog.records) == quiet
        text = " ".join(r.getMessage() for r in caplog.records)
        assert "shares_expired=1" in text and "alice" not in text and "share_" not in text

    run(migrated_dsn, tmp_path, body)


def test_run_to_completion_finishes_the_thread_before_cancellation_surfaces() -> None:
    done: list[str] = []

    def slow() -> str:
        time.sleep(0.3)
        done.append("finished")
        return "ok"

    async def go() -> None:
        task = asyncio.create_task(run_to_completion(slow))
        await asyncio.sleep(0.05)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            assert done == ["finished"]  # the unlink-like work was not abandoned half way
        else:
            raise AssertionError("cancellation was swallowed")

    asyncio.run(go())


def test_gc_removes_empty_shard_directories_but_not_busy_ones(migrated_dsn, tmp_path) -> None:
    async def body(env: Env) -> None:
        orphan = env.blob(b"alone in its shard", age=2 * HOUR)
        shard = env.blobs._path(orphan).parent
        assert (await env.keeper.run_once(utc())).blobs_removed == 1
        assert not shard.exists() and not shard.parent.exists()
        sibling = env.blob(b"sibling", age=2 * HOUR)
        keeper_shard = env.blobs._path(sibling).parent
        (keeper_shard / ("f" * 64)).write_bytes(b"x")  # something else lives in the shard
        (await env.keeper.run_once(utc(), force_blob_gc=True))
        assert keeper_shard.is_dir()

    run(migrated_dsn, tmp_path, body)


def test_a_failed_blob_pass_is_retried_on_the_next_sweep(migrated_dsn, tmp_path) -> None:
    async def body(env: Env) -> None:
        now = utc()
        orphan = env.blob(b"orphan", age=2 * HOUR)
        await env.pool.execute("ALTER TABLE artifact_blobs RENAME TO artifact_blobs_off")
        assert (
            "blobs" in (await env.keeper.run_once(now)).failed
        )  # a real failure of the blobs duty
        await env.pool.execute("ALTER TABLE artifact_blobs_off RENAME TO artifact_blobs")
        retry = await env.keeper.run_once(now + timedelta(minutes=1))  # well inside blob_gc_every
        assert retry.blobs_removed == 1 and not env.blobs.exists(orphan)

    run(migrated_dsn, tmp_path, body)


# -- version purge: only a tombstone past its purge_after hold loses blobs; old versions of live artifacts are kept

DAY = timedelta(days=1)


async def _seed_versions(
    env: Env,
    artifact: str,
    versions: list[tuple[str, bytes, timedelta]],
    *,
    lifecycle: str = "active",
    updated_ago: timedelta = 2 * DAY,
    legal_hold: bool = False,
    purge_after: timedelta | None = None,
) -> dict[str, str]:
    """An artifact with versions ``(id, content, age)`` oldest first (the last is current); returns id -> blob sha.
    ``purge_after`` is an offset from now (negative: already past); None leaves the column NULL."""
    now = utc()
    await env.pool.execute(
        "INSERT INTO artifacts (artifact_id, owner, lifecycle, legal_hold, updated_at, size_bytes, purge_after) "
        "VALUES ($1,'alice',$2,$3,$4,$5,$6)",
        artifact,
        lifecycle,
        legal_hold,
        now - updated_ago,
        len(versions[-1][1]),
        None if purge_after is None else now + purge_after,
    )
    shas: dict[str, str] = {}
    for number, (vid, data, age) in enumerate(versions, start=1):
        sha = env.blob(data, age=2 * HOUR)
        shas[vid] = sha
        await env.pool.execute(
            "INSERT INTO artifact_blobs (sha256, size_bytes) VALUES ($1,$2) ON CONFLICT DO NOTHING",
            sha,
            len(data),
        )
        await env.pool.execute(
            "INSERT INTO artifact_versions (version_id, artifact_id, version_number, output_manifest, created_at) "
            "VALUES ($1,$2,$3,$4::jsonb,$5)",
            vid,
            artifact,
            number,
            json.dumps([{"name": "i.html", "sha256": sha, "size_bytes": len(data)}]),
            now - age,
        )
    await env.pool.execute(
        "UPDATE artifacts SET current_version_id=$2 WHERE artifact_id=$1", artifact, versions[-1][0]
    )
    return shas


async def _version_state(env: Env, vid: str) -> str:
    return str(
        await env.pool.fetchval("SELECT state FROM artifact_versions WHERE version_id=$1", vid)
    )


async def _has_row(env: Env, sha: str) -> bool:
    return bool(await env.pool.fetchval("SELECT 1 FROM artifact_blobs WHERE sha256=$1", sha))


def test_a_tombstone_inside_its_hold_keeps_its_blobs(migrated_dsn, tmp_path) -> None:
    async def body(env: Env) -> None:
        shas = await _seed_versions(
            env,
            "t1",
            [("t1a", b"one", 40 * DAY), ("t1b", b"two", 40 * DAY)],
            lifecycle="tombstoned",
            updated_ago=40 * DAY,  # long past any one-hour grace
            purge_after=10 * DAY,
        )
        for _ in range(2):
            assert (await env.keeper.run_once(utc())).versions_purged == 0
        for vid, sha in shas.items():
            assert await _version_state(env, vid) == "ready"
            assert env.blobs.exists(sha) and await _has_row(env, sha)

    run(migrated_dsn, tmp_path, body)


def test_a_tombstone_past_purge_after_loses_every_version_and_blob(migrated_dsn, tmp_path) -> None:
    async def body(env: Env) -> None:
        shas = await _seed_versions(
            env,
            "t1",
            [("t1a", b"one", 40 * DAY), ("t1b", b"two", 40 * DAY)],
            lifecycle="tombstoned",
            purge_after=-DAY,
        )
        report = await env.keeper.run_once(utc())
        assert report.versions_purged == 2
        for vid, sha in shas.items():
            assert await _version_state(env, vid) == "purged"
            assert not env.blobs.exists(sha) and not await _has_row(env, sha)

    run(migrated_dsn, tmp_path, body)


def test_an_imported_tombstone_without_purge_after_gets_a_hold_and_survives_the_first_pass(
    migrated_dsn, tmp_path
) -> None:
    async def body(env: Env) -> None:
        shas = await _seed_versions(
            env,
            "imp",
            [("i1", b"imported", 90 * DAY)],
            lifecycle="tombstoned",
            updated_ago=90 * DAY,  # the importer copies the source created_at here
            purge_after=None,
        )
        now = utc()
        assert (await env.keeper.run_once(now)).versions_purged == 0
        assert await _version_state(env, "i1") == "ready" and env.blobs.exists(shas["i1"])
        hold = await env.pool.fetchval("SELECT purge_after FROM artifacts WHERE artifact_id='imp'")
        assert hold is not None and timedelta(days=29) < hold - now < timedelta(days=31)
        # the hold is real: it ends 30 days on, and only then do the bytes go
        assert (await env.keeper.run_once(now + 29 * DAY)).versions_purged == 0
        assert (await env.keeper.run_once(now + 31 * DAY)).versions_purged == 1
        assert not env.blobs.exists(shas["i1"])

    run(migrated_dsn, tmp_path, body)


def test_a_legal_hold_tombstone_is_never_purged_or_given_a_date(migrated_dsn, tmp_path) -> None:
    async def body(env: Env) -> None:
        shas = await _seed_versions(
            env, "lh", [("h1", b"held", 3 * DAY)], lifecycle="tombstoned", legal_hold=True
        )
        assert (await env.keeper.run_once(utc() + 400 * DAY)).versions_purged == 0
        assert env.blobs.exists(shas["h1"])
        assert (
            await env.pool.fetchval("SELECT purge_after FROM artifacts WHERE artifact_id='lh'")
            is None
        )

    run(migrated_dsn, tmp_path, body)


def test_old_versions_of_a_live_artifact_survive_and_count_toward_the_quota(
    migrated_dsn, tmp_path
) -> None:
    async def body(env: Env) -> None:
        revisions = [(f"v{i}", f"revision {i}".encode() * 100, (90 - i) * DAY) for i in range(1, 6)]
        shas = await _seed_versions(env, "a1", revisions, updated_ago=80 * DAY)
        await env.pool.execute(
            "INSERT INTO member_usage (member_id, bytes_used) VALUES ('alice', 0)"
        )
        report = await env.keeper.run_once(utc() + 400 * DAY)
        assert report.versions_purged == 0
        for vid, sha in shas.items():
            assert await _version_state(env, vid) == "ready"
            assert env.blobs.exists(sha) and await _has_row(env, sha)
        assert report.usage_corrected == 1
        assert await env.pool.fetchval(
            "SELECT bytes_used FROM member_usage WHERE member_id='alice'"
        ) == sum(len(data) for _, data, _ in revisions)

    run(migrated_dsn, tmp_path, body)


def test_a_retracted_artifact_keeps_its_blobs(migrated_dsn, tmp_path) -> None:
    async def body(env: Env) -> None:
        shas = await _seed_versions(
            env, "gone", [("g1", b"one", 3 * DAY)], lifecycle="retracted", updated_ago=40 * DAY
        )
        assert (await env.keeper.run_once(utc())).versions_purged == 0
        assert env.blobs.exists(shas["g1"]) and await _has_row(env, shas["g1"])

    run(migrated_dsn, tmp_path, body)


def test_a_purge_spares_held_and_shared_versions(migrated_dsn, tmp_path) -> None:
    async def body(env: Env) -> None:
        held = await _seed_versions(
            env, "held", [("h1", b"h-one", 3 * DAY)], lifecycle="tombstoned",
            legal_hold=True, purge_after=-DAY,
        )  # fmt: skip
        shared = await _seed_versions(
            env, "shared", [("s1", b"s-one", 3 * DAY)], lifecycle="tombstoned", purge_after=-DAY
        )
        await env.pool.execute(
            "INSERT INTO shares (share_id, artifact_id, version_id, audience, token_hash, state, entry, created_by) "
            "VALUES ('sh1','shared','s1','public',$1,'live','index.html','alice')",
            os.urandom(32).hex(),
        )
        assert (await env.keeper.run_once(utc())).versions_purged == 0
        for vid in ("h1", "s1"):
            assert await _version_state(env, vid) == "ready"
        for sha in (*held.values(), *shared.values()):
            assert env.blobs.exists(sha) and await _has_row(env, sha)
        await env.pool.execute("UPDATE shares SET state='revoked' WHERE share_id='sh1'")
        assert (await env.keeper.run_once(utc())).versions_purged == 1
        assert await _version_state(env, "s1") == "purged" and not env.blobs.exists(shared["s1"])

    run(migrated_dsn, tmp_path, body)


def test_a_blob_still_used_by_a_kept_version_survives_the_purge(migrated_dsn, tmp_path) -> None:
    async def body(env: Env) -> None:
        shas = await _seed_versions(
            env, "gone", [("g1", b"same", 3 * DAY)], lifecycle="tombstoned", purge_after=-DAY
        )
        kept = await _seed_versions(env, "live", [("k1", b"same", 3 * DAY)])
        assert shas["g1"] == kept["k1"]
        report = await env.keeper.run_once(utc())
        assert report.versions_purged == 1 and await _version_state(env, "g1") == "purged"
        assert env.blobs.exists(kept["k1"]) and await _has_row(env, kept["k1"])

    run(migrated_dsn, tmp_path, body)


def test_a_busy_blob_defers_its_version_to_the_next_pass(migrated_dsn, tmp_path) -> None:
    async def body(env: Env) -> None:
        shas = await _seed_versions(
            env, "a1", [("v1", b"busy old", 3 * DAY)], lifecycle="tombstoned", purge_after=-DAY
        )
        async with env.pool.acquire() as holder:
            await holder.execute(
                "SELECT pg_advisory_lock($1, hashtext($2))", LOCK_NS_BLOB, shas["v1"]
            )
            try:
                assert (await env.keeper.run_once(utc())).versions_purged == 0
                assert await _version_state(env, "v1") == "ready" and env.blobs.exists(shas["v1"])
            finally:
                await holder.execute(
                    "SELECT pg_advisory_unlock($1, hashtext($2))", LOCK_NS_BLOB, shas["v1"]
                )
        assert (await env.keeper.run_once(utc())).versions_purged == 1
        assert not env.blobs.exists(shas["v1"])

    run(migrated_dsn, tmp_path, body)


def test_a_purged_versions_blob_is_not_protected_by_its_manifest(migrated_dsn, tmp_path) -> None:
    """The orphan sweep must treat a purged version's manifest as history, or a blob whose row went would leak."""

    async def body(env: Env) -> None:
        sha = env.blob(b"purged manifest", age=2 * HOUR)
        await env.pool.execute("INSERT INTO artifacts (artifact_id, owner) VALUES ('a1','alice')")
        await env.pool.execute(
            "INSERT INTO artifact_versions (version_id, artifact_id, version_number, state, output_manifest) "
            "VALUES ('v1','a1',1,'purged',$1::jsonb)",
            json.dumps([{"name": "i.html", "sha256": sha, "size_bytes": 1}]),
        )
        assert (await env.keeper.run_once(utc())).blobs_removed == 1 and not env.blobs.exists(sha)

    run(migrated_dsn, tmp_path, body)


def _write_access(folder: Path, people: dict[str, str], *, age: float = 0.0) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "access.json").write_text(
        json.dumps(
            {
                "version": 1,
                "written": time.time() - age,
                "operator": "operator",
                "trusted_groups": [],
                "people": people,
            }
        )
    )


def _with_registry(env: Env, folder: Path) -> Housekeeper:
    from herdr_artifact_host.access_registry import AccessRegistry

    registry = AccessRegistry(folder / "access.json", cache_seconds=0.0)
    return Housekeeper(
        env.pool,
        env.blobs,
        env.service,
        SyncedDirectory(str(env.sync), GROUP).snapshot,
        group=GROUP,
        registry_snapshot=registry.snapshot,
    )


def test_housekeeping_revokes_shares_of_revoked_member_and_keeps_artifacts(
    migrated_dsn, tmp_path
) -> None:
    async def body(env: Env) -> None:
        _write_directory(env.sync, ["alice", "bob"])
        mine = await env.share("alice")
        bare_other = await env.share("bob")
        # a control-plane style creator id for the same member (member:<id>) is matched too
        prefixed = await env.share("member:alice", seen=False)
        _write_access(tmp_path / "access", {"alice": "revoked"})
        keeper = _with_registry(env, tmp_path / "access")
        report = await keeper.run_once(utc())
        assert report.shares_revoked == 2 and report.failed == ()
        assert await env.state(mine) == "revoked" and await env.state(prefixed) == "revoked"
        assert await env.state(bare_other) == "live"
        detail = await env.pool.fetchval(
            "SELECT detail->>'reason' FROM share_events WHERE share_id=$1 AND kind='revoked'", mine
        )
        assert detail == "access_revoked"
        assert await env.pool.fetchval("SELECT count(*) FROM artifacts WHERE owner='alice'") == 1
        assert (
            await env.pool.fetchval("SELECT count(*) FROM member_usage WHERE member_id='alice'")
            == 1
        )

    run(migrated_dsn, tmp_path, body)


def test_housekeeping_revokes_agent_tokens_of_a_registry_revoked_member_only(
    migrated_dsn, tmp_path
) -> None:
    async def body(env: Env) -> None:
        _write_directory(env.sync, ["alice", "bob", "carol"])
        for who in ("alice", "bob", "carol"):
            await env.token(who)
        _write_access(tmp_path / "access", {"alice": "revoked", "bob": "disabled"})
        report = await _with_registry(env, tmp_path / "access").run_once(utc())
        assert report.failed == () and report.tokens_revoked == 1
        live = {
            r["member_id"]
            for r in await env.pool.fetch(
                "SELECT member_id FROM agent_tokens WHERE revoked_at IS NULL"
            )
        }
        assert live == {"bob", "carol"}  # Disable is reversible: bob's token stays

    run(migrated_dsn, tmp_path, body)


def test_housekeeping_disabled_registry_member_keeps_shares(migrated_dsn, tmp_path) -> None:
    async def body(env: Env) -> None:
        _write_directory(env.sync, ["alice", "bob"])
        sids = [await env.share("alice") for _ in range(2)]
        _write_access(
            tmp_path / "access",
            {"alice": "disabled", "bob": "kicked", "carol": "denied", "dave": "pending"},
        )
        report = await _with_registry(env, tmp_path / "access").run_once(utc())
        assert report.shares_revoked == 0
        assert [await env.state(s) for s in sids] == ["live", "live"]

    run(migrated_dsn, tmp_path, body)


def test_housekeeping_without_a_registry_snapshot_revokes_nothing(migrated_dsn, tmp_path) -> None:
    async def body(env: Env) -> None:
        _write_directory(env.sync, ["alice"])
        sid = await env.share("alice")
        _write_access(tmp_path / "access", {"alice": "revoked"}, age=100000)  # stale: no evidence
        report = await _with_registry(env, tmp_path / "access").run_once(utc())
        assert report.shares_revoked == 0 and await env.state(sid) == "live"
        (tmp_path / "access" / "access.json").unlink()  # missing: no evidence
        assert (await _with_registry(env, tmp_path / "access").run_once(utc())).shares_revoked == 0
        assert (await env.keeper.run_once(utc())).shares_revoked == 0  # no registry configured
        assert await env.state(sid) == "live"

    run(migrated_dsn, tmp_path, body)


def test_member_retraction_recovers_for_thirty_days_and_only_unshared_blobs_expire(
    migrated_dsn, tmp_path
):
    async def body(env: Env) -> None:
        shas = await _seed_versions(
            env,
            "gone",
            [("v1", b"one", 3 * DAY), ("v2", b"both", 2 * DAY)],
            lifecycle="retracted",
            purge_after=30 * DAY,
        )
        await _seed_versions(env, "live", [("v3", b"both", 2 * DAY)])
        held = await _seed_versions(
            env,
            "held",
            [("v4", b"hold", DAY)],
            lifecycle="retracted",
            legal_hold=True,
            purge_after=-DAY,
        )
        await env.pool.execute(
            "INSERT INTO member_usage (member_id, bytes_retracted) VALUES ('alice', 11)"
        )
        assert (await env.keeper.run_once(utc() + 29 * DAY)).versions_purged == 0
        assert env.blobs.exists(shas["v1"])
        assert (await env.keeper.run_once(utc() + 31 * DAY)).versions_purged == 2
        assert not env.blobs.exists(shas["v1"]) and not await _has_row(env, shas["v1"])
        assert env.blobs.exists(shas["v2"]) and env.blobs.exists(held["v4"])
        assert (await env.keeper.run_once(utc() + 32 * DAY)).versions_purged == 0
        assert (
            await env.pool.fetchval(
                "SELECT bytes_retracted FROM member_usage WHERE member_id='alice'"
            )
            == 4
        )

    run(migrated_dsn, tmp_path, body)

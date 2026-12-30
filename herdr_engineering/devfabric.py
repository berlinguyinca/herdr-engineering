"""Transparent development service fabric (spec 0110).

A lease registry implementing DevServiceLease with atomic collision-free
external port allocation across hosts, TTL/heartbeat/expiry, stale lease
reconciliation, idempotent registration and private-only addressing.
"""
from __future__ import annotations

import dataclasses
import json
import math
import os
import socket
import threading
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .contracts import DevServiceLease, Route
from .errors import ConflictError

_LO = 18000
_HI = 28999

# Expired/failed leases older than this are dropped from the store on load and
# during reconciliation. Without a retention window the store grows without
# bound (observed: 6,551 leases, 6,408 of them expired -> a 3.8 MB JSON file),
# and every heartbeat rewrites the whole blob, burning a core. Pruning keeps
# the store proportional to live services.
_RETENTION_SECONDS = 24 * 60 * 60  # keep expired leases for 24h


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def _parse_time(iso: str | None):
    if not iso:
        return datetime.now(UTC)
    dt = datetime.fromisoformat(iso)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def _os_port_free(port: int) -> bool:
    """Probe whether the OS has ``port`` bound on loopback.

    EADDRINUSE means taken; any other probe error is treated leniently as
    free (the forwarder's own bind will still fail loudly on a real
    collision).
    """
    import errno
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        s.bind(("127.0.0.1", port))
        return True
    except OSError as exc:
        if exc.errno in (errno.EADDRINUSE, errno.EACCES):
            return False
        return True
    finally:
        s.close()


def _route_key(r):
    """(prefix, host, port) for a Route object or a raw route dict."""
    if isinstance(r, dict):
        return (r.get("prefix"), r.get("host"), r.get("port"))
    return (getattr(r, "prefix", None), getattr(r, "host", None),
            getattr(r, "port", None))


def _routes_equal(a, b) -> bool:
    """Order-insensitive route-list comparison (Route objects and/or dicts)."""
    return sorted(_route_key(r) for r in (a or [])) == \
        sorted(_route_key(r) for r in (b or []))


def _validate_route(r) -> Route:
    """One Route object or raw dict -> a checked Route, else ValueError."""
    if isinstance(r, dict):
        prefix = r.get("prefix")        # checked raw: Route() would turn a blank prefix into the "/" catch-all
        if not isinstance(prefix, str) or not prefix.strip():
            raise ValueError(f"route prefix must be a non-empty path: {prefix!r}")
        try:
            r = Route(**r)
        except (TypeError, AttributeError) as exc:
            raise ValueError(f"invalid route {r!r}: {exc}") from exc
    elif not isinstance(r, Route):
        raise ValueError(f"route must be a Route or a dict, got {type(r).__name__}")
    if not isinstance(r.prefix, str) or not r.prefix.strip():
        raise ValueError(f"route prefix must be a non-empty path: {r.prefix!r}")
    if not isinstance(r.host, str) or not r.host.strip():
        raise ValueError(f"route host must be a non-empty string: {r.host!r}")
    if not isinstance(r.port, int) or isinstance(r.port, bool) or not 0 < r.port < 65536:
        raise ValueError(f"route port out of range: {r.port!r}")
    return r


def _normalize_routes(routes):
    """Route objects or raw dicts (gateway registers pass dicts) -> [Route].

    Validates every item and raises ValueError for the first bad one, so a
    caller never persists a partial or malformed table."""
    if routes is None:
        return []
    if not isinstance(routes, (list, tuple)):
        raise ValueError(f"routes must be a list, got {type(routes).__name__}")
    return [_validate_route(r) for r in routes]


_LEASE_FIELDS = frozenset(f.name for f in dataclasses.fields(DevServiceLease))


def _parse_leases(data: dict) -> dict[str, DevServiceLease]:
    """Parse a store payload into leases.

    to_dict() nests target/owner/health and drops the flat fields, so the
    flat constructor arguments are reconstructed here.
    """
    leases: dict[str, DevServiceLease] = {}
    for raw in data.get("leases", []):
        d = dict(raw)
        target = d.pop("target", None) or {}
        owner = d.pop("owner", None) or {}
        d.pop("health", None)
        d.setdefault("target_machine_id", target.get("machine_id"))
        d.setdefault("target_host", target.get("host"))
        d.setdefault("target_port", target.get("port"))
        d.setdefault("owner_user_id", owner.get("user_id"))
        d.setdefault("owner_herdr_session_id", owner.get("herdr_session_id"))
        d.setdefault("owner_repository", owner.get("repository"))
        d.setdefault("owner_worktree_id", owner.get("worktree_id"))
        d.setdefault("owner_process_id", owner.get("process_id"))
        # A store written by a NEWER version may carry fields this version does not know. Keep the lease and ignore the
        # extras: dropping it would empty the table on a rollback (and on an older standby mirroring a newer active).
        d = {k: v for k, v in d.items() if k in _LEASE_FIELDS}
        try:
            lease = DevServiceLease(**d)
        except (TypeError, ValueError):
            continue  # skip malformed entries rather than losing the whole store
        leases[lease.id] = lease
    return leases


class DevServiceRegistry:
    """Thread-safe, persistent dev-service lease registry."""

    def __init__(self, store_path: Path | None = None,
                 port_range: tuple = (_LO, _HI),
                 lease_ttl_seconds: int = 90) -> None:
        self._path = store_path or Path(
            os.environ.get("HERDR_ENGINEERING_STATE",
                           str(Path.home() / ".local/share/herdr-engineering/state"))) / "leases.json"
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lo, self._hi = port_range
        # "Is this external port usable here?" Defaults to a loopback probe; the gateway swaps in a probe of the
        # addresses its router really binds (the tailnet IP can be held by another gateway while loopback is free).
        self.port_free: Callable[[int], bool] = _os_port_free
        self._ttl = lease_ttl_seconds
        self._leases: dict[str, DevServiceLease] = {}
        self._lock = threading.RLock()
        self._loaded_mtime: tuple[int, int, int] | None = None   # store signature, see _sig()
        self._dirty = False
        self._load()

    def _prune_expired(self, now=None) -> int:
        """Drop expired/failed leases older than the retention window.

        Returns the number pruned. Cheap when the store is already small (the
        common case after the first prune); this is what stops the store from
        growing without bound over weeks of agent churn.
        """
        cutoff = _parse_time(now or _now_iso()) - timedelta(seconds=_RETENTION_SECONDS)
        with self._lock:
            doomed = [lid for lid, lease in self._leases.items()
                      if lease.state in ("expired", "failed")
                      and _parse_time(lease.expires_at or lease.created_at) < cutoff]
            for lid in doomed:
                del self._leases[lid]
        if doomed:
            self._dirty = True
        return len(doomed)

    @property
    def store_path(self) -> Path:
        return self._path

    def port_range(self) -> tuple[int, int]:
        """The gateway's reserved front-door port range (lo, hi).

        The gateway binds this whole range on its bind hosts, not just the
        ports that currently hold leases. Consumers (e.g. the fabric agent)
        must exclude the entire range, not merely the leased subset.
        """
        return self._lo, self._hi

    def _sig(self) -> tuple[int, int, int]:
        """Identity of the store file's current contents. Every write replaces the file
        (new inode), and mtime alone is too coarse: two writers within a kernel tick get
        the same st_mtime, which made a persist skip the cross-process merge and drop
        the other process's lease."""
        st = self._path.stat()
        return st.st_ino, st.st_mtime_ns, st.st_size

    def _load(self) -> None:
        if not self._path.exists():
            self._loaded_mtime = None
            return
        try:
            self._loaded_mtime = self._sig()
            data = json.loads(self._path.read_text())
        except Exception:
            return
        with self._lock:
            self._leases = _parse_leases(data)
        self._prune_expired()

    def reload_if_changed(self) -> bool:
        """Re-read the store if another process changed it on disk.

        The gateway is the registry's primary writer; this is a backstop so a
        gateway restart never loses leases an overlapping process persisted
        (e.g. a register served by an old process that was mid-shutdown).
        """
        with self._lock:  # signature check, read and swap are one step: an older read never replaces newer state
            try:
                mtime = self._sig()
            except OSError:
                return False
            if mtime == self._loaded_mtime:
                return False
            self._loaded_mtime = mtime
            try:
                data = json.loads(self._path.read_text())
            except Exception:
                return False
            fresh = _parse_leases(data)
            for lid, lease in fresh.items():  # health is in-memory only: keep it for leases that survive
                old = self._leases.get(lid)
                if old is not None:
                    lease.health_last_ok_at = old.health_last_ok_at
                    lease.health_last_error = old.health_last_error
            self._leases = fresh
        self._prune_expired()
        return True

    def replace_from_peer(self, leases: list[dict]) -> int:
        """Mirror the active gateway's lease table (standby only). Returns how many leases were taken."""
        cleaned = [{k: v for k, v in dict(lz).items() if k != "url"} for lz in leases]
        parsed = _parse_leases({"leases": cleaned})
        with self._lock:
            self._leases = parsed
            self._persist()
        return len(parsed)

    def renew_all(self) -> int:
        """Give every active lease a fresh TTL (used on promotion so agents have time to re-heartbeat)."""
        now = _now_iso()
        n = 0
        with self._lock:
            for lease in self._leases.values():
                if lease.state == "active":
                    lease.renewed_at = now
                    lease.expires_at = _add_seconds(now, self._ttl)
                    n += 1
            self._persist()
        return n

    def gc(self) -> dict:
        """Drop expired/failed leases past the retention window and persist.

        One-shot maintenance path (CLI ``devfabric gc``) to shrink a store that
        accumulated garbage before pruning existed. Returns stats.
        """
        before = len(self._leases)
        pruned = self._prune_expired()
        self.persist()
        return {"pruned": pruned, "before": before, "after": len(self._leases)}

    def persist(self) -> None:
        """Write the store only if something changed since the last write.

        Batching callers (the gateway's probe loop) mark many leases dirty and
        call this once, instead of writing the whole store per lease (which
        burned a core when the store grew to thousands of leases).
        """
        with self._lock:
            if not self._dirty:
                return
            self._write_store()
            self._dirty = False

    def _write_store(self) -> None:
        try:
            # Cross-process guard (#89): if another process wrote the store
            # since this instance last loaded it, merge their leases in
            # BEFORE replacing the file. Per-lease last-write-wins by
            # renewed_at (ties keep ours: the caller just changed it), so
            # one process's persist can no longer clobber a lease another
            # process just wrote (the whole-record rewrite race).
            try:
                mtime = self._sig()
            except OSError:
                mtime = None
            if (mtime is not None and self._loaded_mtime is not None
                    and mtime != self._loaded_mtime):
                try:
                    external = _parse_leases(json.loads(self._path.read_text()))
                except Exception:
                    external = {}
                for lid, ext in external.items():
                    ours = self._leases.get(lid)
                    if ours is None:
                        self._leases[lid] = ext
                    elif _parse_time(ext.renewed_at or ext.created_at) > \
                            _parse_time(ours.renewed_at or ours.created_at):
                        self._leases[lid] = ext
                self._loaded_mtime = mtime
            payload = {"leases": [lease.to_dict() for lease in self._leases.values()]}
            tmp = self._path.with_suffix(".tmp")
            # Compact JSON (no indent) keeps the store small and the serialization
            # cheap; it is parsed back with json.loads, so the format is internal.
            tmp.write_text(json.dumps(payload, separators=(",", ":"), sort_keys=True))
            os.replace(tmp, self._path)
            try:
                self._loaded_mtime = self._sig()
            except OSError:
                pass
        except OSError:
            pass

    def _persist(self) -> None:
        """Legacy immediate-write helper; equivalent to persist() with force."""
        with self._lock:
            self._dirty = True
        self.persist()



    def _is_port_taken(self, port: int, exclude_id: str | None = None) -> bool:
        for lid, lease in self._leases.items():
            if lid == exclude_id:
                continue
            if lease.external_port == port and lease.state in ("active", "draining", "pending"):
                return True
        return False

    def _allocate_port(self, preferred: int | None = None,
                       exclude_id: str | None = None) -> int:
        """Allocate a collision-free external port.

        ``preferred`` is honored when it is a bindable dev port (>=1024) that
        is free in both the lease registry and the local OS — this is what
        makes ``localhost:4040 -> dev.lan:4040`` port-matching work by default.
        Falls back to the configured range when the preferred port is taken
        (e.g. another host already owns it) or unbindable (privileged).
        """
        if preferred is not None:
            if (preferred >= 1024
                    and not self._is_port_taken(preferred, exclude_id)
                    and self.port_free(preferred)):
                return preferred
        for port in range(self._lo, self._hi + 1):
            if not self._is_port_taken(port, exclude_id) and self.port_free(port):
                return port
        raise ConflictError("no free external dev port in configured range")

    def register(self, *, target_machine_id: str, target_host: str, target_port: int,
                 protocol: str = "http", owner_herdr_session_id: str | None = None,
                 owner_repository: str | None = None, owner_worktree_id: str | None = None,
                 owner_process_id: str | None = None, label: str | None = None,
                 lease_id: str | None = None,
                 preferred_port: int | None = None,
                 routes: list | None = None, origin_port: int | None = None,
                 network_namespace: str | None = None) -> DevServiceLease:
        """Register (or idempotently renew) a lease. Allocates a collision-free port."""
        now = _now_iso()
        if routes is not None:
            routes = _normalize_routes(routes)  # reject a bad table before any state changes
        if lease_id or owner_herdr_session_id or owner_process_id:
            self.reload_if_changed()  # a re-register checks the port against other processes' leases
        with self._lock:
            # Idempotent registration for a stable owner/process identity.
            if owner_herdr_session_id or owner_process_id:
                for lease in self._leases.values():
                    if (lease.owner_herdr_session_id and lease.owner_herdr_session_id == owner_herdr_session_id
                            and lease.owner_process_id and lease.owner_process_id == owner_process_id
                            and lease.target_port == target_port):
                        self._reactivate(lease, now)
                        self._persist()
                        return lease
            if lease_id and lease_id in self._leases:
                lease = self._leases[lease_id]
                self._reactivate(lease, now, preferred_port)
                # Route drift on a stable lease id: apply IN PLACE (same id,
                # same port) so a re-enroll with changed routes takes effect
                # on the gateway too instead of silently keeping the stale
                # routes (#90).
                if routes is not None and not _routes_equal(lease.routes, routes):
                    lease.routes = _normalize_routes(routes)
                self._persist()
                return lease
            # Port-matching is on by default: prefer target_port unless the
            # caller explicitly requested a different preferred port.
            if preferred_port is None:
                preferred_port = target_port
            port = self._allocate_port(preferred=preferred_port)
            lid = lease_id or f"lease_{uuid.uuid4().hex[:16]}"
            expires = _add_seconds(now, self._ttl)
            lease = DevServiceLease(
                id=lid, external_port=port, protocol=protocol,
                target_machine_id=target_machine_id, target_host=target_host,
                target_port=target_port, routes=routes,
                origin_port=origin_port, network_namespace=network_namespace,
                owner_herdr_session_id=owner_herdr_session_id,
                owner_repository=owner_repository,
                owner_worktree_id=owner_worktree_id,
                owner_process_id=owner_process_id,
                label=label, state="active", created_at=now,
                renewed_at=now, expires_at=expires)
            self._leases[lid] = lease
            self._persist()
            return lease

    def _reactivate(self, lease: DevServiceLease, now: str,
                    preferred_port: int | None = None) -> None:
        """Idempotent re-register of an existing lease (caller holds the lock).

        A lapsed lease gets a fresh TTL (otherwise the next reconcile expires it
        again) and, if its external port was handed to another lease in the
        meantime, a new port so two active leases never share one."""
        if (lease.state != "active"
                and self._is_port_taken(lease.external_port, exclude_id=lease.id)):
            lease.external_port = self._allocate_port(
                preferred=preferred_port or lease.target_port, exclude_id=lease.id)
        lease.state = "active"
        lease.renewed_at = now
        lease.expires_at = _add_seconds(now, self._ttl)

    def heartbeat(self, lease_id: str,
                  expected_renewed_at: str | None = None) -> DevServiceLease | None:
        """Renew a lease. With ``expected_renewed_at``, the renewal is issued
        against a base the caller previously observed: if the record moved
        under the caller (another process renewed or re-registered it), the
        stale-base renewal is REFUSED — renewing from the old base would
        clobber the newer state; the caller retries from a fresh read (#89)."""
        self.reload_if_changed()  # see leases other processes wrote before the port-taken check
        with self._lock:
            lease = self._leases.get(lease_id)
            if lease is None:
                return None
            if (expected_renewed_at is not None
                    and lease.renewed_at != expected_renewed_at):
                _log_devfabric("herdr.devfabric", "warning",
                               "heartbeat for %s issued against a stale base "
                               "(observed renewed_at %s, record has %s); "
                               "skipped to avoid clobbering the newer state",
                               lease_id, expected_renewed_at, lease.renewed_at)
                return lease
            if lease.state in ("expired", "failed"):
                if self._is_port_taken(lease.external_port, exclude_id=lease.id):
                    # The port went to another lease while this one lapsed: do
                    # not revive onto it; the caller re-registers (new port).
                    return None
                lease.state = "active"
            lease.renewed_at = _now_iso()
            lease.expires_at = _add_seconds(lease.renewed_at, self._ttl)
            self._persist()
            return lease

    def update_routes(self, lease_id: str, routes: list) -> DevServiceLease | None:
        """Update a lease's routes IN PLACE: same lease id, same external
        port, persisted (#90).

        Replaces the close+re-register churn (fresh port allocation — which
        can land somewhere else when the old forwarder still OS-binds the
        preferred port — plus a forwarder restart and a stale printed
        origin). A running OriginEdge reads ``lease.routes`` per connection,
        so the change takes effect without a restart. Returns the updated
        lease, or None if the id is unknown.
        """
        with self._lock:
            lease = self._leases.get(lease_id)
            if lease is None:
                return None
            lease.routes = _normalize_routes(routes)
            self._persist()
            return lease

    def close(self, lease_id: str) -> bool:
        with self._lock:
            if lease_id in self._leases:
                self._leases[lease_id].state = "expired"
                self._persist()
                return True
            return False

    def mark_health(self, lease_id: str, ok: bool, error: str | None = None) -> None:
        with self._lock:
            lease = self._leases.get(lease_id)
            if lease is None:
                return
            if ok:
                lease.health_last_ok_at = _now_iso()
                lease.health_last_error = None
            else:
                lease.health_last_error = error

    def renew_and_mark(self, lease_id: str, ok: bool, error: str | None = None) -> bool:
        """In-memory probe outcome + TTL renewal for one lease (no persist).

        Returns True if anything changed. The gateway's probe loop calls this
        for every active lease and then ``persist()`` once, so N lease heartbeats
        cost one store write instead of N full-store rewrites.
        """
        now = _now_iso()
        changed = False
        with self._lock:
            lease = self._leases.get(lease_id)
            if lease is None or lease.state != "active":
                return False
            if ok:
                if lease.health_last_ok_at is None:
                    changed = True
                lease.health_last_ok_at = now
                if lease.health_last_error is not None:
                    changed = True
                lease.health_last_error = None
            else:
                if lease.health_last_error != error:
                    changed = True
                lease.health_last_error = error
            # Renew the TTL ONLY on a healthy probe. An unhealthy target must not
            # be renewed, otherwise it never expires and the route never unbinds.
            if ok:
                new_expires = _add_seconds(now, self._ttl)
                if lease.expires_at != new_expires:
                    changed = True
                    lease.renewed_at = now
                    lease.expires_at = new_expires
        if changed:
            with self._lock:
                self._dirty = True
        return changed

    def reconcile(self, now_iso: str | None = None) -> list[str]:
        """Expire stale leases (TTL exceeded). Returns ids expired."""
        now = now_iso or _now_iso()
        expired = []
        with self._lock:
            for lid, lease in self._leases.items():
                if lease.state in ("active", "pending", "draining") and lease.expires_at < now:
                    lease.state = "expired"
                    lease.health_last_error = "lease expired (heartbeat timeout)"
                    expired.append(lid)
        # Drop expired leases past the retention window so the store stays
        # proportional to live services instead of accumulating garbage.
        self._prune_expired(now)
        if expired:
            self._persist()
        elif self._dirty:
            # prune_expired may have dropped leases; persist the smaller store.
            self._persist()
        return expired

    def active_leases(self) -> list[DevServiceLease]:
        self.reconcile()
        with self._lock:
            return [lease for lease in self._leases.values() if lease.state == "active"]

    def get(self, lease_id: str) -> DevServiceLease | None:
        with self._lock:
            return self._leases.get(lease_id)

    def resolve_port(self, external_port: int) -> DevServiceLease | None:
        self.reconcile()
        with self._lock:
            for lease in self._leases.values():
                if lease.external_port == external_port and lease.state == "active":
                    return lease
        return None


class DevServiceForwarder:
    """Binds an allocated external port and TCP-proxies to the lease target.

    This is the data path of the dev fabric: the lease registry decides which
    external port a service owns; the forwarder makes traffic on that port
    actually reach ``target_host:target_port``. HTTP, HTTPS, WebSocket, SSE,
    HMR and generic TCP all flow through the same byte pipe.

    Private-only: when ``private_only`` is set (the default), the bind address
    must be loopback or a private address (RFC1918, link-local, CGNAT, or the
    Tailscale range). Public bind addresses are refused.

    Issue #76: every per-connection step is bounded (connect, peek, pipe) and
    worker failures are non-fatal — a dead or stuck worker can never hold the
    accept/route path or starve subsequent requests.
    """

    def __init__(self, lease: DevServiceLease, bind_host: str = "127.0.0.1",
                 private_only: bool = True,
                 inactivity_timeout: float = 30.0) -> None:
        self.lease = lease
        self.bind_host = bind_host
        self.private_only = private_only
        self.inactivity_timeout = inactivity_timeout
        self._listener: socket.socket | None = None
        self._accept_thread: threading.Thread | None = None
        self._stopping = threading.Event()

    def start(self) -> DevServiceForwarder:
        from .observability import _is_public_ip
        if self.private_only and _is_public_ip(self.bind_host):
            raise ConflictError(
                f"refusing public bind address {self.bind_host} "
                "(dev fabric is private-only)")
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((self.bind_host, self.lease.external_port))
        sock.listen(64)
        sock.settimeout(0.5)
        self._listener = sock

        def _accept_loop() -> None:
            while not self._stopping.is_set():
                try:
                    client, _addr = self._listener.accept()
                except TimeoutError:
                    continue
                except OSError:
                    break
                threading.Thread(target=self._proxy, args=(client,), daemon=True).start()

        self._accept_thread = threading.Thread(target=_accept_loop, daemon=True)
        self._accept_thread.start()
        return self

    def _proxy(self, client: socket.socket) -> None:
        """Route ONE connection to the lease target (bounded; issue #76).

        Failures here are per-connection and non-fatal: log, close the client
        socket and return. The accept loop is a separate thread, so no worker
        can ever wedge the forwarder.
        """
        target = None
        try:
            # Bounded dial (was already 5s, kept explicit).
            target = socket.create_connection(
                (self.lease.target_host, self.lease.target_port), timeout=5)
            proxy_pair(
                client, target,
                inactivity_timeout=self.inactivity_timeout,
            )
        except OSError as exc:
            # Target unreachable: fail the client cleanly (502 when it is an
            # HTTP client) instead of silently resetting; lease stays
            # registered. (Issue #76: a down backend must not hang a request.)
            _log_devfabric("devfabric", "WARNING",
                           "forwarder backend unreachable for %s:%s: %s",
                           self.lease.target_host, self.lease.target_port, exc)
            _send_http_502(client)
        except Exception as exc:  # never let a worker die unlogged (issue #76b)
            _log_devfabric("devfabric", "ERROR",
                           "forwarder connection worker failed for %s:%s: %r",
                           self.lease.target_host, self.lease.target_port, exc)
        finally:
            for s in (client, target):
                if s is not None:
                    try:
                        s.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                    try:
                        s.close()
                    except OSError:
                        pass

    def stop(self) -> None:
        self._stopping.set()
        if self._listener is not None:
            try:
                self._listener.close()
            except OSError:
                pass
            self._listener = None

    @property
    def bound(self) -> bool:
        return self._listener is not None


class _Activity:
    """Connection-wide activity clock shared by both pump directions."""

    def __init__(self) -> None:
        self.last = time.monotonic()
        self.stop = threading.Event()

    def touch(self) -> None:
        self.last = time.monotonic()

    def expired(self, idle: float) -> bool:
        return time.monotonic() - self.last > idle


def enable_keepalive(sock: socket.socket) -> None:
    """TCP keepalive so a peer that vanished without a FIN is reaped by the kernel."""
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        for name, value in (("TCP_KEEPIDLE", 15), ("TCP_KEEPINTVL", 15), ("TCP_KEEPCNT", 4)):
            opt = getattr(socket, name, None)
            if opt is not None:
                sock.setsockopt(socket.IPPROTO_TCP, opt, value)
    except OSError:
        pass


def _env_seconds(name: str, default: float) -> float:
    """A positive, finite number of seconds from the environment, else ``default``."""
    try:
        value = float(os.environ.get(name, default))
    except ValueError:
        return default
    return value if math.isfinite(value) and value > 0 else default


# How long the TLS / header-rewrite path waits for the origin's response head.
RESPONSE_HEAD_TIMEOUT = _env_seconds("HERDR_GATEWAY_RESPONSE_TIMEOUT", 300.0)
RESPONSE_BODY_TIMEOUT = _env_seconds("HERDR_GATEWAY_BODY_TIMEOUT", 300.0)


def _poll_interval(idle: float) -> float:
    return min(1.0, max(idle / 4.0, 0.05))


def _send_all(dst: socket.socket, data: bytes, act: _Activity, idle: float) -> None:
    """``sendall`` that tolerates the short poll timeout and gives up only when
    the whole connection has been idle (or was stopped)."""
    view = memoryview(data)
    while view:
        try:
            sent = dst.send(view)
        except TimeoutError as exc:
            if exc.errno is not None:
                raise  # ETIMEDOUT from TCP keepalive: the peer is gone
            if act.stop.is_set() or act.expired(idle):
                raise
            continue
        view = view[sent:]
        act.touch()


def _pump(src: socket.socket, dst: socket.socket, act: _Activity, idle: float,
          prefix: bytes = b"", *, reset_on_idle: bool = False) -> None:
    """Copy ``src`` -> ``dst``. A recv timeout is NOT an end of stream: the pipe
    ends only when the connection as a whole (either direction) has been idle
    for ``idle`` seconds, so one-way streams (SSE, downloads, a long upload to a
    backend that answers only at the end) keep flowing. A wedged backend (one
    that stops accepting bytes) is caught by write progress: ``_send_all``
    gives up once ``idle`` seconds pass without the socket taking a byte."""
    expired = False
    try:
        if prefix:
            _send_all(dst, prefix, act, idle)
        while not act.stop.is_set():
            try:
                data = src.recv(65536)
            except TimeoutError as exc:
                if exc.errno is not None:
                    raise  # ETIMEDOUT from TCP keepalive: the peer is gone
                if act.expired(idle):
                    expired = True
                    act.stop.set()
                    break
                continue
            if not data:
                break  # orderly half-close: the other direction may continue
            act.touch()
            _send_all(dst, data, act, idle)
    except TimeoutError:
        expired = True
    except (OSError, ValueError):
        # This direction is dead; the other one keeps draining (an origin that
        # answered early and closed must still get its response delivered).
        pass
    finally:
        try:
            if reset_on_idle and expired:
                # A FIN would tell close-delimited HTTP readers that this truncated body is complete.
                import struct
                dst.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                dst.close()
            else:
                dst.shutdown(socket.SHUT_WR)
        except (OSError, ValueError):
            pass


def _close_pair(*socks: socket.socket) -> None:
    for s in socks:
        try:
            s.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            s.close()
        except OSError:
            pass


def _run_pipe(client: socket.socket, target: socket.socket, inactivity_timeout: float,
              client_prefix: bytes = b"") -> None:
    act = _Activity()
    poll = _poll_interval(inactivity_timeout)
    for s in (client, target):
        enable_keepalive(s)
        s.settimeout(poll)
    t1 = threading.Thread(target=_pump, args=(client, target, act, inactivity_timeout, client_prefix),
                          daemon=True)
    t2 = threading.Thread(target=_pump, args=(target, client, act, inactivity_timeout, b""),
                          daemon=True)
    t1.start()
    t2.start()
    # Both pumps end on their own: EOF/error, connection-wide idleness, or a wedged backend.
    t1.join()
    t2.join()
    _close_pair(client, target)


def proxy_pair(client: socket.socket, target: socket.socket,
               inactivity_timeout: float = 30.0) -> None:
    """Bidirectionally pump bytes between two sockets until either closes.

    Protocol-transparent: HTTP/HTTPS/WebSocket/SSE/HMR/generic TCP all flow
    through the same byte pipe. Used by both DevServiceForwarder (per-host
    mode) and the fabric gateway router.

    Issue #76: the pipe is BOUNDED, by whole-connection idleness: bytes moving
    in EITHER direction re-arm one shared ``inactivity_timeout``, so a healthy
    one-way stream is never cut, while a peer that accepts the TCP handshake
    but never reads or responds ends the pipe after the timeout instead of
    blocking the worker forever. A recv timeout alone never half-closes the
    peer. Both sockets are shut down and closed when the pipe ends.
    """
    _run_pipe(client, target, inactivity_timeout)


def _log_devfabric(component: str, level: str, msg: str, *args) -> None:
    """Best-effort structured log line for devfabric data-path events."""
    import logging
    try:
        logging.getLogger(component).log(
            getattr(logging, level, logging.INFO), msg, *args)
    except Exception:
        pass


def _send_http_502(client: socket.socket, reason: str = "backend unavailable",
                   status: str = "502 Bad Gateway", act: _Activity | None = None) -> None:
    """Send a short HTTP 502 so HTTP clients fail cleanly instead of seeing a
    raw TCP reset. Best effort: non-HTTP clients just get a close."""
    if act is not None:
        act.stop.set()  # stop the pump polling this socket before its timeout is switched
    body = f"{reason}\n".encode()
    head = (
        b"HTTP/1.1 " + status.encode() + b"\r\n"
        b"Content-Type: text/plain\r\n"
        b"Connection: close\r\n"
        b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n"
    )
    try:
        client.settimeout(2.0)
        client.sendall(head + body)
    except OSError:
        pass
    finally:
        try:
            client.settimeout(None)
        except OSError:
            pass


# -- Same-origin app edge (path-routing forwarder) ---------------------------
# A dev app is often two (or more) services — e.g. a UI on one port and an API
# on another — but the browser wants ONE origin. The fabric is deliberately an
# L4 byte pipe (one external port -> one target) and stays that way; the
# OriginEdge adds the missing L7 hop: peek the first HTTP request line, pick the
# target by longest-prefix path match, then byte-pipe (reusing the same
# transparent pump, so WS/SSE/HMR still flow). Non-HTTP connections fall back to
# the lease's catch-all target instead of hanging.

_HTTP_METHODS = frozenset(
    {"GET", "POST", "PUT", "DELETE", "HEAD", "OPTIONS", "PATCH", "TRACE", "CONNECT"})


def _peek_request_path(client: socket.socket, timeout: float = 5.0,
                       max_bytes: int = 8192) -> tuple[str | None, bytes]:
    """Read the first HTTP request line.

    Returns ``(path, buffered)``: ``buffered`` is every byte read so far (to be
    replayed to the target) and ``path`` is the request target — or ``None`` when
    the bytes do not look like an HTTP request (e.g. a raw TLS ClientHello).
    """
    client.settimeout(timeout)
    buf = b""
    try:
        while b"\r\n" not in buf and len(buf) < max_bytes:
            chunk = client.recv(4096)
            if not chunk:
                break
            buf += chunk
    except (TimeoutError, OSError):
        pass
    finally:
        try:
            client.settimeout(None)
        except OSError:
            pass
    if not buf:
        return None, buf
    line = buf.split(b"\r\n", 1)[0].decode("latin-1", "replace")
    parts = line.split()
    if len(parts) >= 2 and parts[0].upper() in _HTTP_METHODS:
        return parts[1], buf
    return None, buf


def path_matches(path: str, prefix: str) -> bool:
    """True when ``path`` is under ``prefix`` (``/api`` matches ``/api`` and
    ``/api/...`` but not ``/apix``; ``/`` matches everything)."""
    if prefix == "/":
        return True
    if path == prefix:
        return True
    return path.startswith(prefix.rstrip("/") + "/")


def match_target(path: str | None, routes, fallback_host: str, fallback_port: int):
    """Longest-prefix route match for ``path``; else the fallback target.

    ``path`` may be ``None`` (non-HTTP) -> fallback. Returns ``(host, port)``.
    """
    if path is None or not routes:
        return fallback_host, fallback_port
    best = None
    best_len = -1
    for r in routes:
        if path_matches(path, r.prefix) and len(r.prefix) > best_len:
            best = (r.host, r.port)
            best_len = len(r.prefix)
    return best if best is not None else (fallback_host, fallback_port)


def prefixed_pipe(client: socket.socket, target: socket.socket,
                  client_prefix: bytes = b"", inactivity_timeout: float = 30.0,
                  connect_timeout: float = 5.0) -> None:
    """Like :func:`proxy_pair`, but first flushes ``client_prefix`` (the bytes
    already read while peeking) into the client->target direction.

    Issue #76: the pipe MUST be bounded. A connection whose peer accepts the
    TCP handshake but never reads or responds (e.g. a wedged or crashed
    backend) used to block the worker thread forever inside ``recv``/``sendall``
    — and because the forwarder's accept/route path is single-threaded, that
    one stuck worker wedged the whole forwarder. Now the pipe ends once the
    whole connection (both directions together) has been idle for
    ``inactivity_timeout``; a healthy one-way stream keeps flowing.
    ``connect_timeout`` is kept for API compatibility.
    """
    _run_pipe(client, target, inactivity_timeout, client_prefix)


def _read_head(sock: socket.socket, timeout: float | None = None) -> tuple[bytes, bytes]:
    """Read up to the end of an HTTP head; returns (head incl. blank line, remainder).

    With ``timeout`` the WHOLE head must arrive within that many seconds, else
    ``TimeoutError`` (an ``OSError``) is raised."""
    buf = b""
    deadline = None if timeout is None else time.monotonic() + timeout
    while b"\r\n\r\n" not in buf and len(buf) < 65536:
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("HTTP head not received in time")
            sock.settimeout(remaining)
        chunk = sock.recv(65536)
        if not chunk:
            break
        buf += chunk
    idx = buf.find(b"\r\n\r\n")
    if idx < 0:
        return buf, b""
    return buf[: idx + 4], buf[idx + 4:]


def rewriting_pipe(client: socket.socket, target: socket.socket, port: int, external: str,
                   *, tls: bool = False, rewrite_head: bool = True, forwarded_for: str | None = None,
                   inactivity_timeout: float = 30.0,
                   response_timeout: float | None = None, body_timeout: float | None = None) -> None:
    """Byte-pipe that filters the headers of the origin's responses.

    Each exchange is forced to ``Connection: close`` so every response passes the
    head filter. Upgrade requests (websockets) are passed through untouched.

    The origin may take up to ``response_timeout`` (default ``RESPONSE_HEAD_TIMEOUT``,
    env ``HERDR_GATEWAY_RESPONSE_TIMEOUT``) to send its response head, then the
    client gets a 504. Streaming uses body_timeout (HERDR_GATEWAY_BODY_TIMEOUT,
    default 300 seconds). Idle cuts reset the TCP client to signal truncation."""
    if body_timeout is None:
        body_timeout = RESPONSE_BODY_TIMEOUT
    if response_timeout is None:
        response_timeout = RESPONSE_HEAD_TIMEOUT
    from .urlrewrite import force_close, inject_request_headers, is_upgrade, rewrite_response_head
    for sock in (client, target):
        enable_keepalive(sock)
    try:
        req_head, rest = _read_head(client, inactivity_timeout)
    except OSError:
        return  # idle or vanished client: the caller closes both sockets
    if not req_head:
        return
    if tls and req_head.endswith(b"\r\n\r\n"):
        # TLS ends here: tell the origin the browser spoke https and which name it used.
        host = next((ln.split(b":", 1)[1].strip().decode("latin-1") for ln in req_head.split(b"\r\n")[1:]
                     if ln.lower().startswith(b"host:")), external)
        pairs = {"X-Forwarded-Proto": "https", "X-Forwarded-Host": host}
        if forwarded_for:
            pairs["X-Forwarded-For"] = forwarded_for
        req_head = inject_request_headers(req_head[:-4], pairs) + b"\r\n\r\n"
    upgrade = is_upgrade(req_head)
    if not upgrade and req_head.endswith(b"\r\n\r\n"):
        req_head = force_close(req_head[:-4]) + b"\r\n\r\n"
    if upgrade:
        prefixed_pipe(client, target, client_prefix=req_head + rest,
                      inactivity_timeout=inactivity_timeout)
        return
    act = _Activity()
    poll = _poll_interval(min(inactivity_timeout, body_timeout))
    try:
        target.settimeout(poll)
        client.settimeout(poll)
        _send_all(target, req_head + rest, act, inactivity_timeout)
    except OSError:
        return
    # The upload side must outlive the wait for a slow origin's response head.
    up = threading.Thread(target=_pump, args=(client, target, act, max(inactivity_timeout, response_timeout, body_timeout) + poll),
                          daemon=True)
    up.start()
    try:
        try:
            resp_head, body = _read_head_polled(target, act, response_timeout)
        except TimeoutError as exc:
            if exc.errno is None:
                _send_http_502(client, "origin did not answer in time", status="504 Gateway Timeout", act=act)
            else:  # TCP keepalive gave up on the origin
                _send_http_502(client, "origin connection lost", act=act)
            raise
        except OSError:  # e.g. ECONNRESET before any head byte
            _send_http_502(client, "origin connection lost", act=act)
            raise
        if not resp_head and not body:
            if act.stop.is_set():
                # The upload pump's idle clock expired together with the head deadline
                # and half-closed the origin, which then closed: that is a timeout.
                _send_http_502(client, "origin did not answer in time", status="504 Gateway Timeout", act=act)
            else:  # the origin closed without sending a head byte
                _send_http_502(client, "origin closed the connection without a response", act=act)
            return
        if rewrite_head and resp_head.endswith(b"\r\n\r\n"):
            resp_head = rewrite_response_head(resp_head[:-4], port, external,
                                              "https" if tls else None) + b"\r\n\r\n"
        _pump(target, client, act, body_timeout, prefix=resp_head + body, reset_on_idle=True)
    except OSError:
        act.stop.set()
    finally:
        try:
            client.shutdown(socket.SHUT_WR)
        except OSError:
            pass
        act.stop.set()
    up.join(timeout=5)


def _read_head_polled(sock: socket.socket, act: _Activity, idle: float) -> tuple[bytes, bytes]:
    """Response-head read on a poll-timeout socket: gives up only when the whole
    connection has been idle, and counts received bytes as activity."""
    buf = b""
    while b"\r\n\r\n" not in buf and len(buf) < 65536:
        try:
            chunk = sock.recv(65536)
        except TimeoutError as exc:
            if exc.errno is not None:
                raise  # ETIMEDOUT from TCP keepalive: the origin is gone
            if act.stop.is_set() or act.expired(idle):
                raise
            continue
        if not chunk:
            break
        act.touch()
        buf += chunk
    idx = buf.find(b"\r\n\r\n")
    if idx < 0:
        return buf, b""
    return buf[: idx + 4], buf[idx + 4:]


def route_and_pipe(client: socket.socket, routes, fallback_host: str,
                   fallback_port: int, inactivity_timeout: float = 30.0,
                   peek_timeout: float = 5.0) -> None:
    """Peek the first request line, pick the target (longest-prefix route match,
    else fallback), and byte-pipe. The peeked bytes are replayed first, so the
    target sees the original request intact.

    Issue #76: both the peek and the full pipe are bounded, and per-connection
    failures are non-fatal (log + close the client; never hang). A client that
    connects but never sends a full request line gives up its worker after
    ``peek_timeout`` (falling back to the catch-all target) instead of holding
    it forever; a backend that accepts but never reads ends the pipe after
    ``inactivity_timeout``.
    """
    try:
        path, buffered = _peek_request_path(client, timeout=peek_timeout)
        host, port = match_target(path, routes, fallback_host, fallback_port)
        try:
            target = socket.create_connection((host, port), timeout=5)
        except OSError as exc:
            _log_devfabric("devfabric", "WARNING",
                           "route_and_pipe: target %s:%s unreachable: %s",
                           host, port, exc)
            _send_http_502(client)
            return
        prefixed_pipe(client, target, client_prefix=buffered,
                      inactivity_timeout=inactivity_timeout)
    except Exception as exc:  # worker failures must be non-fatal (issue #76b)
        _log_devfabric("devfabric", "ERROR",
                       "route_and_pipe worker failed: %r", exc)
    finally:
        try:
            client.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            client.close()
        except OSError:
            pass


class OriginEdge:
    """Binds a same-origin lease's external port and routes each connection to
    the matching route target (by URL path) or the lease's catch-all target.

    Same lifecycle as :class:`DevServiceForwarder` (``start``/``stop``/``bound``,
    private-only bind), but multi-target: the lease carries ``routes`` (path ->
    backend) and its own ``target_host``/``target_port`` are the fallback.
    Protocol-transparent after the initial request-line peek.
    """

    def __init__(self, lease: DevServiceLease, bind_host: str = "127.0.0.1",
                 private_only: bool = True) -> None:
        self.lease = lease
        self.bind_host = bind_host
        self.private_only = private_only
        self._listener: socket.socket | None = None
        self._accept_thread: threading.Thread | None = None
        self._stopping = threading.Event()

    def start(self) -> OriginEdge:
        from .observability import _is_public_ip
        if self.private_only and _is_public_ip(self.bind_host):
            raise ConflictError(
                f"refusing public bind address {self.bind_host} "
                "(dev fabric is private-only)")
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((self.bind_host, self.lease.external_port))
        sock.listen(64)
        sock.settimeout(0.5)
        self._listener = sock
        self._accept_thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._accept_thread.start()
        return self

    def _accept_loop(self) -> None:
        routes = self.lease.routes
        fb_host, fb_port = self.lease.target_host, self.lease.target_port
        while not self._stopping.is_set():
            try:
                client, _addr = self._listener.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            threading.Thread(target=route_and_pipe,
                             args=(client, routes, fb_host, fb_port),
                             daemon=True).start()

    def stop(self) -> None:
        self._stopping.set()
        if self._listener is not None:
            try:
                self._listener.close()
            except OSError:
                pass
            self._listener = None

    @property
    def bound(self) -> bool:
        return self._listener is not None


def forwarder_for(lease: DevServiceLease, bind_host: str = "127.0.0.1",
                  private_only: bool = True):
    """The right forwarder for a lease: a multi-target :class:`OriginEdge` when
    the lease carries ``routes`` (same-origin app), else the plain 1:1
    :class:`DevServiceForwarder."""
    if getattr(lease, "routes", None):
        return OriginEdge(lease, bind_host=bind_host, private_only=private_only)
    return DevServiceForwarder(lease, bind_host=bind_host, private_only=private_only)


def _add_seconds(iso: str, seconds: int) -> str:
    from datetime import timedelta
    dt = datetime.fromisoformat(iso)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return (dt + timedelta(seconds=seconds)).isoformat(timespec="milliseconds")

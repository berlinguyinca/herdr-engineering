"""Transparent dev-fabric gateway (spec 0110, component #3).

The gateway is the fleet's single front door for the ``dev:<port>`` address
space. It owns:

- a **control API** (register / heartbeat / close / list / resolve) that host
  registrar commands use to publish leases into the shared registry;
- a **router** that dynamically binds each leased external port on the
  gateway's private interfaces and byte-proxies to the lease's
  ``target_host:target_port`` (protocol-transparent: HTTP/HTTPS/WebSocket/
  SSE/HMR/generic TCP);
- a **probe loop** that TCP-probes every active lease target; a healthy probe
  renews the lease, an unhealthy one does not, so TTL expiry + reconcile
  removes dead routes and frees the port.

Security: control API and router bind to loopback and/or the tailnet only
(private by default); the control API requires a bearer token (secret read
from the environment, a machine-local file or host config, never from the repo).
"""
from __future__ import annotations

import hmac
import json
import os
import socket
import ssl
import stat
import sys
import threading
import time
import urllib.request
import uuid
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .devfabric import DevServiceRegistry, enable_keepalive, proxy_pair, route_and_pipe
from .errors import ConflictError, UnreachableError
from .fabric_named import AcceptBackoff


class GatewayRejected(UnreachableError):
    """The gateway answered 400: it is up and refused this request. Still an UnreachableError for existing callers."""

    def __init__(self, message: str, *, reason: str = "", **kw: Any) -> None:
        super().__init__(message, **kw)
        self.reason = reason


class TokenNotAccepted(UnreachableError):
    """The gateway is up and answered, but did not accept our bearer token (HTTP 401, or the minimal /healthz).
    Different from "down": a caller that infers a dead peer from ``UnreachableError`` must check for this first.
    ``info`` is what the gateway said without a token (``role``, ``epoch``, ``node_id``), possibly empty."""

    def __init__(self, message: str, *, target: str | None = None, info: dict[str, Any] | None = None) -> None:
        super().__init__(message, target=target)
        self.info: dict[str, Any] = info or {}


class TokenUnreadable(UnreachableError):
    """This machine cannot read ITS OWN token (bad file, failed host-config fetch). Says nothing about the
    gateway being down, so it must never be counted as a dead peer."""


class TokenFileMode(OSError):
    """The token file's mode is wider than 0600."""


_warned_token_files: set[str] = set()


_FABRIC_TOKEN_FILE = os.path.join("~", ".config", "herdr-engineering", "fabric-token")


# Unauthenticated callers (session tools using /rewrite) may post at most this much text.
_OPEN_BODY_LIMIT = 64 * 1024
_FABRIC_TOKEN_ENV = "HERDR_ENGINEERING_FABRIC_TOKEN"
_FABRIC_TOKEN_FILE_ENV = "HERDR_ENGINEERING_FABRIC_TOKEN_FILE"
# A superseded token stays valid this long. Well above the agents' host-config refresh (300 s,
# ``host_config.REFRESH_INTERVAL``) so a client that only learns the new token on its next refresh is not locked out.
_TOKEN_ROTATION_GRACE_SECONDS = 3600.0


_HOST_TOKEN_TTL = 300.0       # the agents' host-config refresh (``host_config.REFRESH_INTERVAL``)
_HOST_TOKEN_RETRY = 30.0      # how soon a failed host-config fetch is tried again
_host_token_lock = threading.Lock()
_host_token_state: dict[str, Any] = {}      # {"at": monotonic time of the last forced re-fetch, "failed": bool}


def reset_fabric_token_cache() -> None:
    """Forget when the host config was last re-fetched (tests; the next read re-fetches)."""
    with _host_token_lock:
        _host_token_state.clear()


def _host_config_token() -> str | None:
    """``fabric.token`` of the host config. The host config is memoised per process, so it is dropped every
    ``_HOST_TOKEN_TTL`` seconds and re-fetched: a long-lived gateway or client follows a rotation. Not
    configured (no host.json, a revoked host) is "no token"; a fetch that failed (control plane unreachable,
    no cache) raises ``OSError`` and is tried again after ``_HOST_TOKEN_RETRY`` seconds: an outage, which
    ``host_config()`` memoises, must never read as "no token" (an open gateway)."""
    from . import host_config as hc
    now = time.monotonic()
    with _host_token_lock:
        limit = _HOST_TOKEN_RETRY if _host_token_state.get("failed") else _HOST_TOKEN_TTL
        if now - _host_token_state.get("at", -limit - 1.0) > limit:
            hc.forget_memoised_host_config()
            _host_token_state["at"] = now
            _host_token_state["failed"] = False
    try:
        cfg = hc.host_config()
    except hc.HostConfigUnavailable as exc:
        if exc.permanent:
            return None
        with _host_token_lock:
            _host_token_state["failed"] = True
        raise OSError(f"host configuration unavailable ({exc}); fabric.token cannot be read") from None
    raw = cfg.get("fabric.token")
    return (str(raw).strip() or None) if raw is not None else None   # YAML may hand over an int for digits


def _read_token_file(path: str) -> str | None:
    """The token in ``path``, or None when the file is missing, empty or only whitespace. Same checks as
    ``host_config.read_key_file`` (regular file, no symlink, mode 0600); anything wrong with it raises
    ``OSError`` (``TokenFileMode`` for a wide mode) so callers fail closed."""
    from .host_config import read_key_file
    p = os.path.expanduser(path)
    try:
        st = os.lstat(p)
    except FileNotFoundError:
        return None
    if stat.S_ISREG(st.st_mode) and stat.S_IMODE(st.st_mode) & 0o077:
        raise TokenFileMode(f"fabric token file {p}: unsafe mode {stat.S_IMODE(st.st_mode):04o}; run: chmod 600 {p}")
    try:
        return read_key_file(p, allow_empty=True) or None
    except ValueError as exc:                      # names the path, never the content
        raise OSError(str(exc)) from None


def read_fabric_token(*, strict: bool = True) -> str | None:
    """The fabric bearer token: env var, then the token file (``HERDR_ENGINEERING_FABRIC_TOKEN_FILE`` or
    ``~/.config/herdr-engineering/fabric-token``), then host config ``fabric.token``.

    The file is read on every call (a rotation is followed); the host config is re-fetched every 300 s.
    A missing or empty file with no host-config token means "no token" (None); any other problem (a
    directory where the file should be, a symlink, a mode wider than 0600, non-UTF-8 content, a failed
    host-config fetch) raises ``OSError`` so callers fail closed instead of treating it as "no token".
    ``strict=False`` (clients) warns once about a token file with a wide mode and falls through to host config
    instead of raising, and a failed host-config fetch means "no token" (no bearer is sent); the gateway stays
    strict."""
    env = os.environ.get(_FABRIC_TOKEN_ENV, "").strip()
    if env:
        return env
    path = os.environ.get(_FABRIC_TOKEN_FILE_ENV) or _FABRIC_TOKEN_FILE
    try:
        from_file = _read_token_file(path)
    except TokenFileMode as exc:
        if strict:
            raise
        if path not in _warned_token_files:
            _warned_token_files.add(path)
            print(f"herdr-eng: ignoring {exc}", file=sys.stderr, flush=True)
        from_file = None
    if from_file:
        return from_file
    from .secrets import read_secret
    stored = read_secret(_FABRIC_TOKEN_ENV, {}, strict=strict)      # ~/.config/herdr-engineering/secrets/<NAME>
    if stored:
        return stored.strip()
    try:
        return _host_config_token()
    except OSError:
        if strict:
            raise
        return None      # a client with no token sends no bearer and lets the gateway decide


def _is_ip_literal(host: str) -> bool:
    """True when ``host`` is already an IPv4 literal (no DNS needed)."""
    if ":" in host:  # IPv6 literals in URLs need brackets; treat as hostname
        return False
    try:
        socket.inet_aton(host)
        return True
    except OSError:
        return False


def _resolve_host_bounded(host: str, timeout: float = 5.0) -> str:
    """Resolve ``host`` to an IPv4 literal with a hard deadline.

    Python's ``socket``/``urllib`` timeouts do NOT bound ``getaddrinfo``: the
    timeout is applied only after DNS, during the TCP connect/read. If the
    system resolver stalls (e.g. systemd-resolved wedged on a split-DNS query
    for a ``*.lan`` name served by a local CoreDNS), ``getaddrinfo`` blocks
    forever and a host registrar silently stops scanning -- the long-run
    "agent hang" observed in the field. Resolving on a daemon worker with a
    bounded join closes that gap: a stalled resolver surfaces as a normal,
    bounded ``UnreachableError`` (which the caller retries next cycle) instead
    of an unbounded hang.
    """
    if _is_ip_literal(host):
        return host
    result: list = []

    def _lookup() -> None:
        try:
            result.append(
                socket.getaddrinfo(host, None, socket.AF_INET, socket.SOCK_STREAM))
        except Exception as exc:  # noqa: BLE001 - surfaced as UnreachableError
            result.append(exc)

    worker = threading.Thread(target=_lookup, daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        # Resolver is wedged; the daemon thread is abandoned (won't block exit).
        raise UnreachableError(f"DNS resolution timed out for {host}",
                               target=host)
    infos = result[0]
    if isinstance(infos, BaseException):
        raise UnreachableError(f"could not resolve {host}: {infos}",
                               target=host)
    try:
        return infos[0][4][0]
    except (IndexError, TypeError):
        raise UnreachableError(f"no IPv4 address for {host}", target=host) from None


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists but owned by another user
    except OSError:
        return False


def tailnet_ipv4() -> str | None:
    """Best-effort discovery of this host's Tailscale IPv4 (no dependency on
    the tailscale CLI being on PATH for the caller)."""
    import subprocess
    try:
        out = subprocess.run(["tailscale", "ip", "-4"], capture_output=True,
                             text=True, timeout=5)
        if out.returncode == 0:
            return out.stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def magicdns_name() -> str | None:
    """Stable Tailscale MagicDNS name for this host (e.g. bender.<net>.ts.net)."""
    import subprocess
    try:
        out = subprocess.run(["tailscale", "status", "--json"],
                             capture_output=True, text=True, timeout=10)
        if out.returncode == 0:
            data = json.loads(out.stdout)
            return data.get("Self", {}).get("DNSName", "").rstrip(".") or None
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    return None


class GatewayRouter:
    """Dynamically binds leased external ports and proxies to lease targets.

    A port is bound the moment a lease becomes active and unbound when the
    lease closes or expires, so the gateway never holds listeners for
    unleased ports.
    """

    def __init__(self, bind_hosts: list[str]) -> None:
        self._bind_hosts = [h for h in bind_hosts if h]
        # HTTPS on the SAME port as plain HTTP: the first byte of a connection says which (0x16 = TLS handshake).
        self.tls_context: ssl.SSLContext | None = None
        self.access = None   # AccessPolicy | None: who may open a leased port (default: any peer, as before)
        self.external_for: Callable[[int], str | None] = lambda port: None   # set by the gateway
        self._listeners: dict[int, list[socket.socket]] = {}
        self._accept_threads: dict[int, list[threading.Thread]] = {}
        self._lock = threading.RLock()

    def bind(self, port: int, target_host: str, target_port: int,
             routes: list | None = None, rewrite: str | None = None) -> bool:
        with self._lock:
            if port in self._listeners:
                return True
            listeners: list[socket.socket] = []
            threads: list[threading.Thread] = []
            for host in self._bind_hosts:
                try:
                    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    s.bind((host, port))
                    s.listen(64)
                    s.settimeout(0.5)
                except OSError:
                    continue  # interface not available here
                listeners.append(s)
                threads.append(threading.Thread(target=self._accept_loop,
                                                args=(s, port, target_host, target_port, routes, rewrite),
                                                daemon=True))
            if not listeners:
                for s in listeners:
                    s.close()
                return False
            self._listeners[port] = listeners
            self._accept_threads[port] = threads
            for t in threads:
                t.start()
            return True

    def _accept_loop(self, listener: socket.socket, port: int,
                     target_host: str, target_port: int,
                     routes: list | None = None, rewrite: str | None = None) -> None:
        policy = AcceptBackoff(f"port {port}")
        while True:
            try:
                client, _addr = listener.accept()
            except TimeoutError:
                with self._lock:
                    if port not in self._listeners:
                        break
                continue
            except OSError as exc:
                if policy.fatal(exc):
                    break
                with self._lock:
                    if port not in self._listeners:
                        break
                time.sleep(policy.delay_for(exc))
                continue
            policy.ok()
            threading.Thread(target=self._proxy_one,
                             args=(client, target_host, target_port, routes, rewrite, port),
                             daemon=True).start()

    def set_tls(self, context: ssl.SSLContext | None) -> None:
        """Install (or, with None, remove) the server context. New connections use it at once; open ones are unaffected."""
        self.tls_context = context

    def _terminate_tls(self, client: socket.socket) -> tuple[socket.socket | None, bool]:
        """Return (socket, is_tls). A handshake that fails drops the connection: plaintext is never offered on it."""
        ctx = self.tls_context
        if ctx is None:
            return client, False
        try:
            client.settimeout(5.0)
            first = client.recv(1, socket.MSG_PEEK)
            if first != b"\x16":
                client.settimeout(None)
                return client, False
            tls = ctx.wrap_socket(client, server_side=True)
            tls.settimeout(None)
            return tls, True
        except (OSError, ssl.SSLError):
            try:
                client.close()
            except OSError:
                pass
            return None, False

    def _proxy_one(self, client: socket.socket, target_host: str,
                   target_port: int, routes: list | None = None,
                   rewrite: str | None = None, port: int | None = None, external: str | None = None) -> None:
        if self.access is not None and self.access.enforcing:
            try:
                peer = client.getpeername()[0]
            except OSError:
                peer = None
            allowed, why = self.access.decide(peer)
            if not allowed:
                # Dropped before TLS/HTTP: an unauthorised peer learns nothing about what is behind the port.
                from .devfabric import _log_devfabric
                _log_devfabric("fabric", "WARNING", "denied %s on :%s (%s)", peer, port, why)
                try:
                    client.close()
                except OSError:
                    pass
                return
        enable_keepalive(client)
        client, tls = self._terminate_tls(client)
        if client is None:
            return
        if tls and not routes:
            external = external or (self.external_for(port) if port is not None else None)
            target = None
            try:
                target = socket.create_connection((target_host, target_port), timeout=5)
                from .devfabric import rewriting_pipe
                try:
                    peer = client.getpeername()[0]
                except OSError:
                    peer = None
                rewriting_pipe(client, target, target_port, external or rewrite or f"{target_host}:{port}",
                               tls=True, rewrite_head=external is not None, forwarded_for=peer)
            except OSError:
                pass
            finally:
                for s in (client, target):
                    if s is not None:
                        try:
                            s.close()
                        except OSError:
                            pass
            return
        if (rewrite or external) and not routes:
            target = None
            try:
                target = socket.create_connection((target_host, target_port), timeout=5)
                from .devfabric import rewriting_pipe
                rewriting_pipe(client, target, target_port, external or rewrite)
            except OSError:
                pass
            finally:
                for s in (client, target):
                    if s is not None:
                        try:
                            s.close()
                        except OSError:
                            pass
            return
        if routes:
            route_and_pipe(client, routes, target_host, target_port)
            return
        target = None
        try:
            target = socket.create_connection((target_host, target_port), timeout=5)
            proxy_pair(client, target)
        except OSError:
            pass  # target down: drop connection; probe loop will expire the lease
        finally:
            for s in (client, target):
                if s is not None:
                    try:
                        s.close()
                    except OSError:
                        pass

    def unbind(self, port: int) -> bool:
        with self._lock:
            listeners = self._listeners.pop(port, None)
            threads = self._accept_threads.pop(port, [])
        if not listeners:
            return False
        for s in listeners:
            try:
                s.close()
            except OSError:
                pass
        # Join the accept loops: a close() while accept() is in flight can
        # still let ONE connection through, so wait for the threads to exit
        # before declaring the port released.
        for t in threads:
            t.join(timeout=2.0)
        return True

    def bound_ports(self) -> list[int]:
        with self._lock:
            return sorted(self._listeners)

    def can_bind(self, port: int) -> bool:
        """True when ``port`` is free on every address this router binds (hosts missing on this machine are ignored)."""
        import errno
        with self._lock:
            if port in self._listeners:
                return False
        for host in self._bind_hosts:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                s.bind((host, port))
            except OSError as exc:
                if exc.errno in (errno.EADDRINUSE, errno.EACCES):
                    return False
            finally:
                s.close()
        return True


class FabricGateway:
    """Control API + router + probe loop for the shared dev-fabric registry."""

    def __init__(self, registry: DevServiceRegistry,
                 router: GatewayRouter, control_host: str = "127.0.0.1",
                 control_port: int = 29999, url_base: str | None = None,
                 probe_interval: float = 15.0, token: str | None = None,
                 reset_lock: bool = False, rewrite_headers: bool = False,
                 allowed_target_networks: tuple[str, ...] = (), public_scheme: str = "http",
                 peer_url: str | None = None, node_id: str | None = None, promote_after: int = 3,
                 auto_ha: bool = True, url_aliases: tuple[str, ...] = (),
                 named_domain: str | None = None, named_port: int = 443,
                 apex_upstream: tuple[str, int] | None = None,
                 host_routes: dict[str, tuple[str, int]] | None = None,
                 allow_open: bool = False, rotation_grace: float | None = None) -> None:
        self.registry = registry
        registry.port_free = router.can_bind
        # Stable service-name URLs (https://<service>.<named_domain>[:named_port]); off unless a domain is given
        # AND the listener bound, so a URL is never advertised that nothing serves.
        self.named_domain = named_domain
        self.named_port = named_port
        self.named_front = None
        self.apex_upstream = apex_upstream
        self.host_routes = dict(host_routes or {})
        # Other names this fabric answers to (legacy dev.lan next to the public fleet name); accepted when
        # resolving URLs, never produced.
        self.url_aliases = tuple(dict.fromkeys(a.lower().strip(".") for a in url_aliases if a))
        # Lease targets are limited to loopback + the tailnet (+ these CIDRs): anything else
        # would let a token holder aim the gateway at arbitrary internal services (SSRF).
        self.allowed_target_networks = tuple(allowed_target_networks)
        # Scheme advertised in canonical URLs. Stays http until a TLS listener is configured.
        self.public_scheme = public_scheme
        # High availability (active/standby peers). Without ``peer_url`` this gateway is always the active one, as before.
        # The registry is soft state that the hosts' fabric agents re-register, so a promoted standby needs only a recent
        # mirror to avoid a gap; correctness never depends on it.
        self.peer_url = peer_url.rstrip("/") if peer_url else None
        self.node_id = node_id or socket.gethostname()
        self.promote_after = max(1, promote_after)
        self.role = "active"
        self.epoch = 0
        self._peer_failures = 0
        # False lets a caller (tests) drive _ha_step itself instead of racing the probe thread.
        self.auto_ha = auto_ha
        # Opt-in: rewrite loopback URLs in Location / CORS / cookie-domain headers
        # of HTTP leases to the fabric address (forces Connection: close).
        self.rewrite_headers = rewrite_headers
        self.router = router
        self.control_host = control_host
        self.control_port = control_port
        # Allow taking over a stale lock (e.g. after a hard crash / SIGKILL that
        # could not release it). Needed in containers where the entrypoint is
        # always PID 1, so a stale lock from a previous container (pid=1) would
        # otherwise be mistaken for a live instance. Caller is responsible for
        # ensuring no other gateway is actually running.
        self.reset_lock = reset_lock
        # Stable base for the dev:<port> address (MagicDNS name preferred,
        # falling back to the tailnet IP or the control host).
        self.url_base = url_base or magicdns_name() or tailnet_ipv4() or control_host
        self.probe_interval = probe_interval
        # token="" is an explicit "no auth" (tests, loopback tools); allow_open lets a gateway with no token
        # configured serve open. Otherwise a missing token rejects every control request (fail closed).
        self._fixed_token = token
        self.allow_open = allow_open or token == ""
        self.rotation_grace = float(_TOKEN_ROTATION_GRACE_SECONDS if rotation_grace is None else rotation_grace)
        self._token_lock = threading.Lock()
        self._last_token: str | None = None
        self._prev_tokens: dict[str, float] = {}     # superseded token -> accepted until (monotonic)
        self._token_unreadable = False
        self.peer_unauthorised = False
        self.peer_info: dict[str, Any] = {}          # what an unauthorised peer told us without a token
        self._warned_unauthorised = False
        self._unauth_cycles = 0
        self._standby_cycles = 0
        self._httpd: ThreadingHTTPServer | None = None
        self._probe_thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._sync_router()

    @property
    def token(self) -> str | None:
        """The current bearer token. Re-read on every use so a rotated token file is followed without a
        restart (the file must be replaced atomically: write a temp file, then rename). A token seen once is
        never forgotten (a vanished file must not reopen the API), and every superseded token stays valid for
        ``rotation_grace`` so a mistyped or torn value cannot evict the real previous one. An unreadable file
        keeps the last known token; with none known the gateway fails closed (see ``accepts``)."""
        if self._fixed_token is not None:
            return self._fixed_token or None
        try:
            fresh = read_fabric_token()
            unreadable = False
        except OSError:
            fresh, unreadable = None, True
        now = time.monotonic()
        with self._token_lock:
            self._token_unreadable = unreadable
            if fresh and fresh != self._last_token:
                if self._last_token:
                    self._prev_tokens[self._last_token] = now + self.rotation_grace
                self._last_token = fresh
            self._prev_tokens = {t: until for t, until in self._prev_tokens.items() if until > now}
            return self._last_token

    @property
    def control_auth(self) -> str:
        """"token" (enforced), "unreadable" (the token cannot be read: every control request is rejected),
        "closed" (no token and not ``allow_open``: every control request is rejected) or "open"."""
        if self.token:
            return "token"
        if self._token_unreadable:
            return "unreadable"
        return "open" if self.allow_open else "closed"

    def accepts(self, presented: str | None) -> bool:
        """True when ``presented`` matches the current token (or a previous one inside its rotation grace)."""
        current = self.token
        if not current:
            return self.allow_open and not self._token_unreadable
        presented = presented or ""
        if hmac.compare_digest(presented.encode(), current.encode()):
            return True
        now = time.monotonic()
        with self._token_lock:
            prev = list(self._prev_tokens.items())
        ok = False
        for tok, until in prev:                      # no early exit: keep the work independent of which matched
            ok |= now < until and hmac.compare_digest(presented.encode(), tok.encode())
        return ok

    # -- router sync -------------------------------------------------------
    def _sync_router(self) -> None:
        """Bind all active leases and unbind ports with no active lease."""
        if self.role != "active":
            for port in self.router.bound_ports():
                self.router.unbind(port)
            return
        active = {lease.external_port: lease for lease in self.registry.active_leases()}
        for port, lease in active.items():
            if not self.router.bind(port, lease.target_host, lease.target_port,
                                    rewrite=self._rewrite_target(lease)):
                # stale binding to a different target: release so the next
                # cycle rebinds to the current one
                self.router.unbind(port)
        for port in self.router.bound_ports():
            if port not in active:
                self.router.unbind(port)

    # -- high availability ----------------------------------------------------
    def _peer(self) -> FabricClient:
        client = FabricClient(self.peer_url, token=self.token)
        return client

    def _peer_health(self) -> dict[str, Any] | None:
        """The peer's full health, or None when it is down OR did not accept our token. ``peer_unauthorised``
        tells the two apart: a reachable peer that answers a minimal /healthz is alive, so it must never count
        toward a promotion (a token written on one node of the pair only would otherwise make the open node
        promote itself over the tokened one)."""
        self.peer_unauthorised = False
        self.peer_info = {}
        try:
            health = self._peer().healthz()
        except TokenNotAccepted as exc:
            self.peer_unauthorised, self.peer_info = True, exc.info
            return None
        except TokenUnreadable:
            self.peer_unauthorised = True            # our own token cannot be read: says nothing about the peer
            return None
        except Exception:
            return None
        return health if isinstance(health, dict) and health.get("ok") else None

    def _choose_initial_role(self) -> None:
        """Start as standby when the peer is already serving; otherwise take over (epoch above anything seen)."""
        peer = self._peer_health()
        if self.peer_unauthorised:
            # Alive but we cannot read its state: serving beside it could mean two actives, so start as
            # standby; _ha_step decides deterministically (see _ha_step_unauthorised).
            self.role = "standby"
            self.epoch = int(self.peer_info.get("epoch") or 0)
            print("fabric gateway: the peer is reachable but this node cannot use its token with it; starting as "
                  "standby (give both nodes the same token)", file=sys.stderr, flush=True)
        elif peer and peer.get("role") == "active":
            self.role, self.epoch = "standby", int(peer.get("epoch", 0))
        else:
            self.role = "active"
            self.epoch = int(peer.get("epoch", 0)) + 1 if peer else max(self.epoch, 1)

    def _wins_against(self, peer: dict[str, Any]) -> bool:
        """Two actives: the higher epoch keeps serving; equal epochs fall back to the smaller node id."""
        theirs = int(peer.get("epoch", 0))
        if self.epoch != theirs:
            return self.epoch > theirs
        return self.node_id <= str(peer.get("node_id", ""))

    def promote(self) -> None:
        self.epoch += 1
        self.role = "active"
        self._peer_failures = 0
        self._unauth_cycles = self._standby_cycles = 0
        self.registry.renew_all()
        self._sync_router()

    def demote(self) -> None:
        self.role = "standby"
        self._unauth_cycles = self._standby_cycles = 0
        self._sync_router()

    def _ha_step(self) -> None:
        """One peer check: mirror while standby, promote after ``promote_after`` misses, resolve a double-active."""
        peer = self._peer_health()
        if peer is None and self.peer_unauthorised:
            self._ha_step_unauthorised()
            return
        self._warned_unauthorised = False
        self._unauth_cycles = 0
        if self.role == "standby":
            if peer is None:
                self._peer_failures += 1
                if self._peer_failures >= self.promote_after:
                    self.promote()
                return
            if peer.get("role") == "active":
                self._peer_failures = 0
                self.epoch = max(self.epoch, int(peer.get("epoch", 0)))
                try:
                    self.registry.replace_from_peer(self._peer().list().get("leases", []))
                except Exception:
                    pass
            elif self.node_id <= str(peer.get("node_id", "")):
                self.promote()   # both standby (e.g. both restarted): the smaller node id takes over
            else:
                # the smaller node id is not promoting (for instance it cannot use its token): do not wait forever
                self._standby_cycles += 1
                if self._standby_cycles >= 2 * self.promote_after:
                    self.promote()
            return
        if peer and peer.get("role") == "active" and not self._wins_against(peer):
            self.demote()

    def _ha_step_unauthorised(self) -> None:
        """The peer answers but this node cannot read it (token mismatch, or our own token unreadable). The peer
        is alive, so it never counts as a miss. Role and epoch come from its tokenless /healthz when it gave
        them, which keeps exactly one node active: a node without a token never promotes over (and yields to) a
        tokened peer; two tokened nodes with different tokens settle by node id; an unreadable peer that may
        be active is never promoted over."""
        self._peer_failures = 0
        if not self._warned_unauthorised:
            self._warned_unauthorised = True
            print("fabric gateway: HA PEER NOT READABLE: it is reachable but this node's token does not work with "
                  "it (or cannot be read); give both nodes the same token. Deterministic fallback in use",
                  file=sys.stderr, flush=True)
        info = self.peer_info
        peer_role = info.get("role")
        if self.role == "active":
            if peer_role == "active":
                peer_tokened = info.get("auth") == "token"
                if self.token and not peer_tokened:
                    return                           # a tokened node never yields to a tokenless one
                if peer_tokened and not self.token or not self._wins_against(info):
                    self.demote()                    # tokenless yields to tokened; otherwise epoch, then node id
            return
        if peer_role == "active" and info.get("auth") == "token":
            self._unauth_cycles = 0                  # a tokened active peer keeps serving: wait
            return
        if peer_role not in ("standby", "active"):
            self._unauth_cycles = 0                  # unknown (our own token unreadable): wait
            return
        self._unauth_cycles += 1
        if not self.token:
            return                                   # tokenless never promotes over a tokened peer
        if self._unauth_cycles >= self.promote_after and (
                self.node_id <= str(info.get("node_id", "")) or self._unauth_cycles >= 2 * self.promote_after):
            self.promote()

    def _rewrite_target(self, lease) -> str | None:
        if self.rewrite_headers and lease.protocol == "http":
            return f"{self.url_base}:{lease.external_port}"
        return None

    # -- probe loop ---------------------------------------------------------
    def _probe(self) -> None:
        while not self._stop.is_set():
            try:
                # Pick up store changes made by an overlapping process
                # (e.g. a register served by a gateway that was mid-shutdown).
                self.registry.reload_if_changed()
                if self.peer_url and self.auto_ha:
                    self._ha_step()
                changed = False
                for lease in (self.registry.active_leases() if self.role == "active" else ()):
                    ok, err = _tcp_probe(lease.target_host, lease.target_port)
                    # Batch: update health + renew TTL in memory for every lease,
                    # then persist once below. (The old code persisted per lease,
                    # so with N active leases it rewrote the whole store N times
                    # per cycle — a core-burning cost once the store bloated.)
                    if self.registry.renew_and_mark(lease.id, ok, err):
                        changed = True
                # Drop expired leases past the retention window; keeps the store
                # proportional to live services (was: thousands of dead leases).
                if changed:
                    self.registry.persist()
                self.registry.reconcile()
                # Self-heal the router: bind active leases, unbind ports whose
                # lease expired/closed. (active_leases() reconciles internally,
                # so the expired ids are consumed there — syncing is the robust
                # way to release their ports.)
                self._sync_router()
            except Exception:
                pass  # probe cycle is best-effort; never kill the loop
            # Load-aware backoff: during a build storm / host overload the probe
            # cycle (network probes + store writes) would add CPU pressure. Back
            # off the housekeeping cadence up to 4x rather than skip it entirely
            # (leases still renew, just less often than their 90s TTL).
            self._stop.wait(self._effective_probe_interval())

    def _effective_probe_interval(self) -> float:
        """Scale the probe interval up when the host is under sustained load."""
        load = _host_load_per_core()
        if load > 4.0:
            return self.probe_interval * 4
        if load > 2.0:
            return self.probe_interval * 2
        return self.probe_interval

    # -- lifecycle -----------------------------------------------------------
    def _lock_path(self) -> Path:
        return self.registry.store_path.parent / "gateway.lock"

    def _acquire_lock(self) -> None:
        """Refuse to run two gateways over one registry store.

        Lock content is ``pid:nonce`` so two gateway instances in the same
        process (tests) are also distinguished, while a same-pid restart
        after a crash can still take over a stale lock.
        """
        lock_path = self._lock_path()
        if self.reset_lock and lock_path.exists():
            try:
                lock_path.unlink()
            except OSError:
                pass  # best-effort; re-check below
        if lock_path.exists():
            try:
                old_pid, _, _nonce = (lock_path.read_text() or "").strip().partition(":")
                old_pid = int(old_pid or 0)
            except (ValueError, OSError):
                old_pid = 0
            if old_pid:
                if old_pid == os.getpid():
                    raise ConflictError(
                        "another fabric gateway instance is already running in "
                        "this process; stop it first")
                if _pid_alive(old_pid):
                    raise ConflictError(
                        f"another fabric gateway is already running (pid {old_pid}); "
                        f"stop it or wait for it to exit")
        try:
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            lock_path.write_text(f"{os.getpid()}:{uuid.uuid4().hex[:8]}")
        except OSError:
            pass  # lock is best-effort; the store remains the source of truth

    def _release_lock(self) -> None:
        lock_path = self._lock_path()
        try:
            content = (lock_path.read_text() or "").strip()
            if content.startswith(f"{os.getpid()}:"):
                lock_path.unlink()
        except (OSError, ValueError):
            pass

    def start(self) -> FabricGateway:
        self._acquire_lock()
        if self.peer_url:
            self._choose_initial_role()
        self._sync_router()
        handler = _make_handler(self)
        self._httpd = ThreadingHTTPServer((self.control_host, self.control_port), handler)
        # port 0 lets the OS pick a free control port (tests)
        self.control_port = self._httpd.server_address[1]
        self._httpd.daemon_threads = True
        threading.Thread(target=self._httpd.serve_forever, daemon=True).start()
        self._probe_thread = threading.Thread(target=self._probe, daemon=True)
        self._probe_thread.start()
        self._start_named_front()
        return self

    def _start_named_front(self) -> None:
        if not self.named_domain:
            return
        from .devfabric import _log_devfabric
        from .fabric_named import NamedFront
        front = NamedFront(self.router, lambda: [lz.to_dict() for lz in self.registry.active_leases()],
                           self.named_domain, self.named_port,
                           apex_hosts=(self.named_domain, self.url_base, *self.url_aliases), apex_target=self.apex_upstream,
                           host_routes=self.host_routes)
        try:
            front.start()
        except OSError as exc:
            _log_devfabric("fabric", "WARNING", "stable service names disabled: %s", exc)   # URLs stay port-based; nothing misleading is advertised
            return
        self.named_front = front

    def stop(self) -> None:
        self._stop.set()
        if self.named_front is not None:
            self.named_front.stop()
            self.named_front = None
        self._release_lock()
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
        for port in self.router.bound_ports():
            self.router.unbind(port)

    # -- API ops (called by the HTTP handler) --------------------------------
    def op_register(self, body: dict[str, Any]) -> dict[str, Any]:
        from .fabric_urls import validate_target_host
        validate_target_host(str(body.get("target_host", "")), self.allowed_target_networks)
        # Route hosts are connect targets too: same SSRF rules as the lease target.
        routes = body.get("routes")
        for route in routes if isinstance(routes, list) else ():
            host = route.get("host") if isinstance(route, dict) else getattr(route, "host", None)
            validate_target_host(str(host or ""), self.allowed_target_networks)
        target_port = int(body["target_port"])
        preferred_port = body.get("preferred_port")
        lease = self.registry.register(
            target_machine_id=body["target_machine_id"],
            target_host=body["target_host"],
            target_port=target_port,
            protocol=body.get("protocol", "http"),
            owner_herdr_session_id=body.get("owner_herdr_session_id"),
            owner_repository=body.get("owner_repository"),
            owner_worktree_id=body.get("owner_worktree_id"),
            owner_process_id=body.get("owner_process_id"),
            label=body.get("label"),
            lease_id=body.get("lease_id"),
            # Port-matching by default: prefer external dev.<port> == target port
            # (localhost:4040 -> dev.lan:4040). Falls back to the range when the
            # preferred port is taken by another host or unbindable.
            preferred_port=target_port if preferred_port is None else int(preferred_port),
            # Optional same-origin routes: [{prefix, host, port}, ...]. When
            # present, the gateway edge splits this origin by path (the lease's
            # own target is the catch-all); when absent, plain 1:1 forwarding.
            routes=body.get("routes"),
            origin_port=int(body["origin_port"]) if body.get("origin_port") is not None else None,
            network_namespace=body.get("network_namespace"))
        if not self.router.bind(lease.external_port, lease.target_host, lease.target_port,
                                routes=lease.routes, rewrite=self._rewrite_target(lease)):
            # Never hand out a lease nothing is listening for: release it so the caller retries on another port.
            self.registry.close(lease.id)
            raise ConflictError(f"could not bind external port {lease.external_port} on this gateway")
        return {"lease": lease.to_dict(), "url": self.stable_url(lease.external_port)}

    def op_heartbeat(self, lease_id: str) -> dict[str, Any]:
        lease = self.registry.heartbeat(lease_id)
        return {"ok": lease is not None,
                "lease": lease.to_dict() if lease else None}

    def op_close(self, lease_id: str) -> dict[str, Any]:
        lease = self.registry.get(lease_id)
        ok = self.registry.close(lease_id)
        if ok and lease is not None:
            self.router.unbind(lease.external_port)
        return {"ok": ok}

    def op_list(self) -> dict[str, Any]:
        leases = self.registry.active_leases()
        out = []
        for lease in leases:
            d = lease.to_dict()
            named = self.named_url(d)
            out.append(dict(d, url=named or self.stable_url(lease.external_port), port_url=self.stable_url(lease.external_port),
                            **({"named_url": named} if named else {})))
        return {"leases": out}

    def op_resolve(self, port: int) -> dict[str, Any]:
        lease = self.registry.resolve_port(port)
        return {"port": port,
                "lease": lease.to_dict() if lease else None,
                "url": self.stable_url(port) if lease else None}

    def stable_url(self, port: int) -> str:
        return f"{self.public_scheme}://{self.url_base}:{port}"

    def named_url(self, lease: dict[str, Any]) -> str | None:
        """``https://<service>.<domain>[:port]`` for a lease, only while the named front is actually serving."""
        front = self.named_front
        if front is None:
            return None
        netloc = front.netloc_of(str(lease.get("id")), self.public_scheme == "https")
        return f"{self.public_scheme}://{netloc}" if netloc else None

    def enable_tls(self, context: ssl.SSLContext) -> None:
        """Serve HTTPS on every leased port (same port as HTTP) and advertise https URLs."""
        self.router.external_for = lambda port: f"{self.url_base}:{port}"
        self.router.set_tls(context)
        self.public_scheme = "https"

    def disable_tls(self) -> None:
        self.router.set_tls(None)
        self.public_scheme = "http"

    def op_resolve_loopback(self, port: int, from_machine: str | None = None,
                            service: str | None = None) -> dict[str, Any]:
        """Which fabric address owns loopback ``port`` as seen from ``from_machine``."""
        from .urlrewrite import AmbiguousTarget, resolve_loopback
        leases = [lse.to_dict() for lse in self.registry.active_leases()]
        try:
            res = resolve_loopback(port, leases, from_machine=from_machine,
                                   url_base=self.url_base, service=service)
        except AmbiguousTarget as exc:
            return {"status": 409, "error": str(exc)}
        if res is None:
            return {"status": 200, "port": port, "lease": None, "url": None}
        return {"status": 200, "port": port, "lease": res.lease,
                "url": f"http://{res.external}"}

    def op_resolve_urls(self, urls: list[str], source_machine: str | None = None,
                        source_namespace: str | None = None) -> dict[str, Any]:
        """Batch canonical-URL resolution for the dashboard (never mutates the originals)."""
        from .fabric_urls import resolve_url
        leases = [lse.to_dict() for lse in self.registry.active_leases()]
        return {"resolutions": [resolve_url(u, leases, url_base=self.url_base, source_machine=source_machine,
                                            scheme=self.public_scheme, aliases=self.url_aliases,
                                            source_namespace=source_namespace, named=self.named_url).to_dict() for u in urls[:200]]}

    def op_names(self) -> dict[str, Any]:
        """The names a URL may carry to count as the fabric's (the browser builds its link detector from this)."""
        return {"url_base": self.url_base, "aliases": list(self.url_aliases), "scheme": self.public_scheme}

    def op_rewrite(self, text: str, from_machine: str | None = None) -> dict[str, Any]:
        from .urlrewrite import rewrite_text
        leases = [lse.to_dict() for lse in self.registry.active_leases()]
        out, notes = rewrite_text(text, leases, from_machine=from_machine, url_base=self.url_base)
        return {"text": out, "ambiguous": notes}


def _host_load_per_core() -> float:
    """One-minute host load average divided by CPU count (0.0 when unknown).

    Used to back off the probe cadence under a build storm / overload so the
    gateway stops adding CPU pressure (it already competes with the agents' own
    builds for cores). In a container this reflects the host's load.
    """
    try:
        with open("/proc/loadavg") as f:
            one = float(f.read().split()[0])
    except (OSError, ValueError, IndexError):
        return 0.0
    cores = os.cpu_count() or 1
    return one / cores


def _tcp_probe(host: str, port: int, timeout: float = 2.0) -> tuple[bool, str | None]:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True, None
    except OSError as exc:
        return False, str(exc)


def _make_handler(gateway: FabricGateway):
    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:  # silence request logging
            pass

        def _send(self, code: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, sort_keys=True).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _authorized(self) -> bool:
            header = self.headers.get("Authorization", "")
            presented = header[7:] if header.startswith("Bearer ") else None
            return gateway.accepts(presented)

        def do_GET(self) -> None:  # noqa: N802 (http.server API)
            authorized = self._authorized()
            if self.path == "/healthz" and not authorized:
                # Container healthchecks carry no token: say only whether the gateway is alive.
                front = gateway.named_front
                ok = front is None or front.healthy()
                # role/epoch/node_id are not secret: an HA peer with a different token still needs them to keep
                # exactly one node active.
                self._send(200 if ok else 503, {"ok": ok, "role": gateway.role, "epoch": gateway.epoch,
                                                "node_id": gateway.node_id,
                                                "auth": gateway.control_auth})
                return
            if not authorized and not self.path.startswith("/resolve-loopback/"):
                self._send(401, {"error": "unauthorized"})
                return
            if self.path == "/list":
                self._send(200, gateway.op_list())
                return
            if self.path.startswith("/resolve/"):
                try:
                    port = int(self.path.rsplit("/", 1)[1])
                except ValueError:
                    self._send(400, {"error": "bad port"})
                    return
                self._send(200, gateway.op_resolve(port))
                return
            if self.path.startswith("/resolve-loopback/"):
                from urllib.parse import parse_qs, urlsplit
                u = urlsplit(self.path)
                q = parse_qs(u.query)
                try:
                    port = int(u.path.rsplit("/", 1)[1])
                except ValueError:
                    self._send(400, {"error": "bad port"})
                    return
                res = gateway.op_resolve_loopback(port, (q.get("from") or [None])[0],
                                                  (q.get("service") or [None])[0])
                if not authorized:
                    # Session tools carry no token: they get only the fabric address (what /rewrite also hands
                    # out), not the lease record (owner, target host/machine) nor the machines named in a 409.
                    res.pop("lease", None)
                    if "error" in res:
                        res["error"] = f"port {port} is served by more than one machine"
                self._send(res.pop("status"), res)
                return
            if self.path == "/names":
                self._send(200, gateway.op_names())
                return
            if self.path == "/healthz":
                lo, hi = gateway.registry.port_range()
                front = gateway.named_front
                ok = front is None or front.healthy()   # a dead named accept thread: Docker must see it
                self._send(200 if ok else 503, {"ok": ok, "bound_ports": gateway.router.bound_ports(),
                                 "url_base": gateway.url_base, "url_aliases": list(gateway.url_aliases),
                                 "named_domain": gateway.named_domain if gateway.named_front else None, "role": gateway.role,
                                 "epoch": gateway.epoch, "node_id": gateway.node_id,
                                 "port_lo": lo, "port_hi": hi})
                return
            self._send(404, {"error": "not found"})

        def do_POST(self) -> None:  # noqa: N802 (http.server API)
            authorized = self._authorized()
            if not authorized and self.path != "/rewrite":
                self._send(401, {"error": "unauthorized"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length < 0:
                    raise ValueError("negative length")
                if not authorized and length > _OPEN_BODY_LIMIT:
                    self._send(413, {"error": "body too large"})
                    return
                body = json.loads(self.rfile.read(length) or b"{}")
                if not isinstance(body, dict):
                    raise ValueError("not an object")
            except (ValueError, json.JSONDecodeError):
                self._send(400, {"error": "invalid json"})
                return
            if gateway.role != "active" and self.path in ("/register", "/heartbeat", "/close"):
                self._send(503, {"error": "standby", "active": gateway.peer_url})
                return
            if self.path == "/register":
                try:
                    self._send(200, gateway.op_register(body))
                except (KeyError, ValueError) as exc:
                    self._send(400, {"error": f"bad register body: {exc}"})
                except ConflictError as exc:
                    self._send(409, {"error": str(exc)})
                return
            if self.path == "/resolve-urls":
                urls = body.get("urls")
                if not isinstance(urls, list) or not all(isinstance(u, str) for u in urls):
                    self._send(400, {"error": "urls must be a list of strings"})
                    return
                ns = body.get("source_namespace")
                if not (ns is None or (isinstance(ns, str) and len(ns) <= 64)):
                    self._send(400, {"error": "source_namespace must be a short string"})
                    return
                self._send(200, gateway.op_resolve_urls(urls, body.get("source_machine"), ns))
                return
            if self.path == "/heartbeat":
                lease_id = body.get("lease_id", "")
                self._send(200, gateway.op_heartbeat(lease_id))
                return
            if self.path == "/close":
                lease_id = body.get("lease_id", "")
                self._send(200, gateway.op_close(lease_id))
                return
            if self.path == "/rewrite":
                res = gateway.op_rewrite(str(body.get("text", "")), body.get("from"))
                if not authorized:               # the notes name the machines of an ambiguous port
                    res["ambiguous"] = ["ambiguous loopback port left unchanged" for _ in res["ambiguous"]]
                self._send(200, res)
                return
            self._send(404, {"error": "not found"})

    return _Handler


class FabricClient:
    """Client used by host registrar commands to publish leases to the gateway."""

    def __init__(self, gateway_url: str, token: str | None = None) -> None:
        self.gateway_url = gateway_url.rstrip("/")
        self._token = token                              # None: resolve per request (a rotated file is followed)
        self._resolved: tuple[str, float] | None = None  # (url-with-IP, monotonic ts)

    @property
    def token(self) -> str | None:
        return self._token if self._token is not None else read_fabric_token(strict=False)

    def _control_url(self) -> str:
        """The gateway URL with its hostname replaced by a resolved IPv4.

        Requests therefore never depend on an unbounded ``getaddrinfo`` at
        request time (see ``_resolve_host_bounded``). The result is cached
        (tailnet IPs are stable) and refreshed on a timer and on connection
        failure.
        """
        now = time.monotonic()
        if self._resolved and now - self._resolved[1] < 300:
            return self._resolved[0]
        url = self._resolve_to_ip(self.gateway_url)
        self._resolved = (url, now)
        return url

    @staticmethod
    def _resolve_to_ip(url: str) -> str:
        from urllib.parse import urlparse, urlunparse
        parts = urlparse(url)
        host = parts.hostname or ""
        if not host:
            return url
        ip = _resolve_host_bounded(host)
        if ip == host:
            return url  # already an IP literal
        netloc = f"{ip}:{parts.port}" if parts.port else ip
        if parts.username or parts.password:
            userinfo = parts.username or ""
            if parts.password:
                userinfo = f"{userinfo}:{parts.password}"
            netloc = f"{userinfo}@{netloc}"
        return urlunparse((parts.scheme, netloc, parts.path,
                           parts.params, parts.query, parts.fragment))

    def _host_header(self) -> str:
        """The original host[:port] from the configured URL. The gateway
        routes on path only, but preserving the Host keeps any proxy/middlebox
        and the gateway's logs consistent with the configured name."""
        from urllib.parse import urlparse
        parts = urlparse(self.gateway_url)
        host = parts.hostname or ""
        return f"{host}:{parts.port}" if parts.port else host

    def _req(self, method: str, path: str, payload: dict | None = None) -> dict:
        url = self._control_url() + path
        data = json.dumps(payload or {}).encode()
        try:
            token = self.token
        except OSError as exc:
            raise TokenUnreadable(f"fabric token unavailable: {exc}", target=url) from exc
        req = urllib.request.Request(url, data=data, method=method, headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token or ''}",
            "Host": self._host_header(),
        })
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                raise TokenNotAccepted(f"fabric gateway rejected the token (401) for {url}", target=url) from exc
            if exc.code == 400:   # the gateway refused the request itself (e.g. a bad route table): not an outage
                try:
                    reason = str(json.loads(exc.read()).get("error", ""))
                except Exception:  # noqa: BLE001 - an unreadable body still means "rejected"
                    reason = ""
                raise GatewayRejected(f"fabric gateway error 400 for {url}" + (f": {reason}" if reason else ""),
                                      target=url, reason=reason) from exc
            raise UnreachableError(f"fabric gateway error {exc.code} for {url}",
                                   target=url) from exc
        except Exception as exc:
            # A stale cached IP (tailnet renumber) or transient failure: drop
            # the cache so the next call re-resolves before we give up.
            self._resolved = None
            raise UnreachableError(f"fabric gateway unreachable: {exc}", target=url) from exc

    def register(self, **kwargs: Any) -> dict[str, Any]:
        return self._req("POST", "/register", kwargs)

    def heartbeat(self, lease_id: str) -> dict[str, Any]:
        return self._req("POST", "/heartbeat", {"lease_id": lease_id})

    def close(self, lease_id: str) -> dict[str, Any]:
        return self._req("POST", "/close", {"lease_id": lease_id})

    def list(self) -> dict[str, Any]:
        return self._req("GET", "/list")

    def resolve(self, port: int) -> dict[str, Any]:
        return self._req("GET", f"/resolve/{port}")

    def resolve_urls(self, urls: list[str], source_machine: str | None = None,
                     source_namespace: str | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {"urls": urls, "source_machine": source_machine}
        if source_namespace:
            body["source_namespace"] = source_namespace
        return self._req("POST", "/resolve-urls", body)

    def names(self) -> dict[str, Any]:
        return self._req("GET", "/names")

    def healthz(self) -> dict[str, Any]:
        """The gateway's full health payload. A gateway answers a missing or wrong token with only
        ``ok``, ``role``, ``epoch``, ``node_id`` and ``auth`` (so the container healthcheck needs no token); that is "reachable, but not
        authorised", not healthy, so it raises."""
        health = self._req("GET", "/healthz")
        if "auth" in health or set(health) <= {"ok"}:      # only the tokenless reply has "auth" (or is a bare ok)
            raise TokenNotAccepted("fabric gateway reachable but the token was not accepted (minimal /healthz)",
                                   target=self.gateway_url, info=health)
        return health


def gateway_url_from_config(config: dict[str, Any], *, fabric_url: str | None = None) -> str | None:
    """Control-plane URL for the fabric gateway from config.

    ``fabric.gateway_url`` may be the full control URL (http://host:port) or
    just the stable base (host or MagicDNS name); a bare base is given the
    default control port. Empty/absent means "no remote gateway" (local mode).
    """
    fabric = config.get("fabric") or {}
    # The central host config (fabric.url) wins over the local config file.
    from .host_config import host_value
    base = (fabric_url if fabric_url is not None else host_value("fabric.url")) \
        or fabric.get("gateway_url")
    if not base:
        return None
    base = base.rstrip("/")
    if base.startswith("http://") or base.startswith("https://"):
        return base
    return f"http://{base}:{fabric.get('control_port', 29999)}"

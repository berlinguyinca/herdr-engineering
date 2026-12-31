"""Evidence-based project and commit links for provider projections.

Forge repository identity is stable across discovered service ports. Explicit
project overrides may group several repositories without conflating their runs.
"""
from __future__ import annotations

import copy
import json
import os
import re
from collections import defaultdict
from urllib.parse import unquote, urlsplit

from .ci_reports import normalize_provider_url
from .redact import redact_text

_FULL_COMMIT = re.compile(r"(?:[a-fA-F0-9]{40}|[a-fA-F0-9]{64})\Z")
_PROJECT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}\Z")


def repository_language(value):
    """Accept one bounded provider-reported label, never infer from names."""
    if not isinstance(value, str) or len(value) > 100 or not value.isprintable():
        return None
    value = value.strip()
    if not value or "[REDACTED]" in value or redact_text(value) != value:
        return None
    return value


def cached_github_languages(monitor):
    """Optional cache enrichment must not make CI depend on GitHub availability."""
    lookup = getattr(monitor, "repository_languages", None)
    if not callable(lookup):
        return {}
    try:
        languages = lookup()
        return languages if isinstance(languages, dict) else {}
    except Exception:
        return {}


def canonical_repository(value, *, forge_host=None):
    """Normalize an explicit forge repository URL/identity, never a cwd/name."""
    if not isinstance(value, str) or not value.strip() or len(value) > 2048:
        return None
    value = value.strip()
    if value.startswith("/") or any(ord(char) < 32 for char in value):
        return None
    # Git's scp transport is not a URL, but carries an explicit forge host.
    scp = re.fullmatch(r"[^/@:]+@([^/:]+):(.+)", value)
    if scp:
        value = f"ssh://{scp.group(1)}/{scp.group(2)}"
    if "://" not in value:
        first = value.split("/", 1)[0]
        if "." in first and "/" in value:
            value = "https://" + value
        elif isinstance(forge_host, str) and re.fullmatch(r"[A-Za-z0-9.-]+(?::[0-9]{1,5})?", forge_host):
            value = f"https://{forge_host}/{value}"
        else:
            return None
    try:
        parsed = urlsplit(value)
        if parsed.scheme not in {"https", "http", "ssh", "git"} or not parsed.hostname:
            return None
        host = parsed.hostname.lower().rstrip(".")
        # Distinct hosted forge origins must not collide. Transport-default ports
        # disappear; a nonstandard forge port is retained as part of its origin.
        port = parsed.port
        defaults = {"https": 443, "http": 80, "ssh": 22, "git": 9418}
        if port and port != defaults[parsed.scheme]:
            host += f":{port}"
    except ValueError:
        return None
    path = unquote(parsed.path).strip("/")
    if path.endswith(".git"):
        path = path[:-4]
    parts = path.split("/")
    if len(parts) < 2 or any(not part or part in {".", ".."} for part in parts):
        return None
    if any(char.isspace() or ord(char) < 32 or char in "?#\\" for char in path):
        return None
    if host == "github.com":
        path = path.lower()  # GitHub owner/repository names are case insensitive.
    return f"{host}/{path}"


def _origin(host):
    if not isinstance(host, str) or not re.fullmatch(r"[A-Za-z0-9.-]+(?::[0-9]{1,5})?", host):
        return None
    authority = canonical_repository("https://" + host + "/org/repo")
    return authority.split("/",1)[0] if authority else None


def _anchored_origin(host, anchor):
    # Inventory authorities have already applied the transport's default
    # port. Reapplying HTTPS defaults changes the origin of an SSH clone.
    if anchor and isinstance(host, str) and host.lower() == anchor.split("/",1)[0]:
        return host.lower()
    return _origin(host)


def _resolved_path(value, raw, host, anchor):
    normalized = canonical_repository(value, forge_host=host)
    if (normalized and anchor and isinstance(raw,str) and "://" not in raw and "@" not in raw
            and not raw.strip().startswith("//") and host == anchor.split("/",1)[0]
            and (not canonical_repository(raw) or raw.strip().lower().startswith(host.lower()+"/")
                 or normalized.split("/",1)[1] == raw.strip().strip("/"))
            and normalized.split("/",1)[0] == _origin(host)):
        return host + "/" + normalized.split("/",1)[1]
    return normalized


def _forge_link(value, host, identity=None):
    """Resolve web links without treating a dotted repository owner as a host."""
    if not isinstance(value, str):
        return value
    value = value.strip()
    if value.startswith("//"):
        return "https:" + value
    origin = _origin(host)
    if origin and value.startswith("/"):
        return f"https://{origin}{value}"
    if origin and identity and "://" not in value:
        path = identity.split("/", 1)[1]
        candidate = value.lower() if origin == "github.com" else value
        if candidate == path or candidate.startswith(path + "/"):
            return f"https://{origin}/{value}"
    if _qualified(value, origin):
        return "https://" + value
    return value


def _owner_path(value, host):
    """An owner and repository alone cannot include a forge authority."""
    if host and isinstance(value,str) and re.fullmatch("[^/@:]+/[^/]+", value.strip().rstrip("/")):
        return "https://" + host + "/" + value.strip()
    return value


def _qualified(value, host):
    if not isinstance(value, str) or not host:
        return False
    parts = value.strip().rstrip("/").split("/")
    return len(parts) >= 3 and (parts[0].lower() == host or _origin(parts[0]) == host)


def _display_name(value):
    """A single path segment names a repository for people; it claims no owner or forge."""
    return (isinstance(value, str) and value.strip() not in {"", ".", ".."}
            and not re.search(r"[/\\:@?#\x00-\x1f]", value.strip()))


def _identities(record, *, inventory=None):
    result = set()
    if record.get("repository_identity_conflict"):
        return {None}
    host = _origin(record.get("forge_host"))
    if record.get("forge_host") not in (None, "") and not host:
        return {None}
    fields = ("repository_id", "forge_url", "repository_url", "repo_url", "clone_url", "repository")
    # Resolve the origin before interpreting any relative web link. A nested
    # namespace may contain dots and must not supply a competing hostname.
    anchors, fallback, transports = set(), set(), set()
    for field in fields:
        raw = record.get(field)
        if not isinstance(raw, str):
            continue
        absolute = canonical_repository(_forge_link(raw, None))
        if (field == "repository_id" and record.get("repository_id_format") == "canonical-v1"
                and record.get("forge_host") and "://" not in raw
                and raw.startswith(record["forge_host"] + "/") and raw.count("/") >= 2
                and all(segment not in {"",".",".."} for segment in raw.split("/"))
                and not any(c.isspace() or c in "?#\\" for c in raw)):
            # A normalized ID may contain an actual .git suffix, percent
            # escapes or a port that was nondefault on its original transport.
            absolute = raw.strip("/")
            if absolute.startswith("github.com/"):
                absolute = absolute.lower()
        if absolute:
            if "://" in raw or raw.startswith("//") or "@" in raw:
                transports.add(absolute)
            if field in {"clone_url","repository_id"} or "://" in raw or raw.startswith("//") or "@" in raw:
                anchors.add(absolute)
            else:
                fallback.add(absolute)
    if not anchors and not host:
        anchors = fallback
    path = record.get("repository")
    if host and not anchors and isinstance(path,str) and "://" not in path and not path.startswith("//") and not _qualified(path,host):
        relative = canonical_repository("https://" + host + "/" + path.lstrip("/"))
        if relative:
            anchors.add(relative)
    if transports:
        anchors = transports
    anchor = inventory or (next(iter(anchors)) if len(anchors) == 1 else None)
    if anchor:
        host = _anchored_origin(record.get("forge_host"), anchor) or anchor.split("/",1)[0]
    for field in fields:
        value = record.get(field)
        if field == "repository_id" and anchor and value == anchor and record.get("repository_id_format") == "canonical-v1":
            result.add(anchor)
            continue
        if field == "repository" and anchor and _display_name(value):
            continue  # the qualified fields already settled the identity
        if isinstance(value,str) and value.strip().startswith("/"):
            value = _forge_link(value,host,anchor)
        elif (field == "repository_id" and host and transports and isinstance(value, str)
              and "://" not in value and "@" not in value
              and _resolved_path("https://" + host + "/" + value.strip(),value,host,anchor) in transports):
            value = "https://" + host + "/" + value.strip()
        elif field.endswith("_url"):
            value = _forge_link(value, host, anchor)
        elif field == "repository" and host and isinstance(value,str) and not value.startswith("/"):
            # Inventory repository is the relative forge path, including
            # subgroups. Only a transport URL or explicit repo ID sets origin.
            if ("://" not in value and "@" not in value
                    and (not _qualified(value,host) or anchor == _resolved_path("https://" + host + "/" + value.strip(),value,host,anchor))):
                value = "https://" + host + "/" + value
        # A previously normalized ID already includes the forge origin.
        # Other fields may legitimately be relative paths starting with the host label.
        if _qualified(value,host):
            value = "https://" + value.strip()
        value = _owner_path(value, host)
        identity = _resolved_path(value, record.get(field), host, anchor)
        if identity:
            result.add(identity)
        elif value not in (None, "") and (host or not isinstance(value, str) or "://" in value or value.startswith("//")):
            return {None}
    if host is not None and result:
        if not isinstance(host, str) or any(r.split("/",1)[0] != host.lower().rstrip(".") for r in result):
            # Preserve an explicit contradiction rather than reinterpreting
            # a fully qualified repository as a path relative to this host.
            result.add(None)
    return result


def _identity(record):
    identities = _identities(record)
    # Conflicting advertised origins must not silently pick one association.
    return next(iter(identities)) if len(identities) == 1 else None


def _commit(record):
    commits = {value.lower() for field in ("commit_sha", "commit", "revision")
               if isinstance(value := record.get(field), str) and _FULL_COMMIT.fullmatch(value)}
    return next(iter(commits)) if len(commits) == 1 else None


def _project_mapping():
    path = os.environ.get("HERDR_ENGINEERING_PROJECT_REPOS_FILE")
    if not path:
        return {}, "default", None
    try:
        with open(os.path.expanduser(path)) as stream:
            text = stream.read(65537)
        if len(text) > 65536:
            raise ValueError("mapping too large")
        raw = json.loads(text)
        if not isinstance(raw, dict) or len(raw) > 1000:
            raise ValueError("mapping must be an object")
        mapping = {}
        for key, project in raw.items():
            identity = canonical_repository(key)
            if not identity or not isinstance(project, str) or not _PROJECT_ID.fullmatch(project):
                raise ValueError("invalid project mapping")
            if identity in mapping and mapping[identity] != project:
                raise ValueError("conflicting project mapping")
            mapping[identity] = project
        return mapping, "configured", None
    except (OSError, ValueError, UnicodeError):
        return {}, "error", "Project repository mapping could not be read or is invalid."


def load_project_index():
    """Read the bounded repository/project mapping once for a bulk projection.

    An empty mapping is a valid frozen index, including invalid/missing config.
    """
    return _project_mapping()[0]


def project_for_repository(repository, *, project_index=None):
    """Apply the bounded shared-project mapping, defaulting to forge identity."""
    identity = canonical_repository(repository)
    if identity is None:
        return None
    mapping = load_project_index() if project_index is None else project_index
    return mapping.get(identity, identity)


def _related_records(repo):
    """Index native sessions by the exact forge and revision advertised by the agent."""
    sessions = defaultdict(dict)
    for record in repo.list_sessions():
        persisted = record.get("repository_id")
        if (isinstance(persisted, str) and persisted.count("/") >= 2 and "://" not in persisted
                and not record.get("forge_host") and _origin(persisted.split("/", 1)[0])):
            # The stored ID already normalized default ports for the original
            # transport. Reapplying HTTPS defaults to an SSH ID can change it.
            authority, path = persisted.split("/",1)
            identity = persisted.lower() if authority.lower() == "github.com" else authority.lower() + "/" + path
            other = {**record, "repository_id":None}
            if _identities(other) - {identity} or record.get("repository_identity_conflict"):
                identity = None
        else:
            identity = _identity(record)
        commit = _commit({"commit_sha": record.get("commit_sha")})
        session_id = record.get("session_id")
        if identity and commit and isinstance(session_id, str) and session_id.strip():
            sessions[identity, commit][session_id] = {"session_id": session_id}
    return sessions


# Only a commit page names the commit in full; "tree/<sha>/..." may also be a branch.
_PAGE_COMMIT = re.compile(r"(?:^|/)commits?/([0-9a-fA-F]{40}|[0-9a-fA-F]{64})(?:/|\Z)")


def _repository_page(link, identity):
    """The path of a web link below its own repository, or None.

    A forge never has a repository below another one, so every such page belongs to ``identity``.
    A commit page that names no full commit is no evidence.
    """
    if not link or not identity or not link.startswith(identity + "/"):
        return None
    page = link[len(identity) + 1:]
    if re.match(r"(?:-/)?commit(?:/|\Z)", page) and not _PAGE_COMMIT.search(page):
        return None
    return page


def annotate_ci_history(view, repo, *, repository_languages=None):
    """Apply the same exact repository/commit associations to flat history."""
    result = annotate_ci({**view, "pipelines": {"history": view.get("pipelines", [])}}, repo,
                         repository_languages=repository_languages)
    result["pipelines"] = result["pipelines"].get("history", [])
    return result


def annotate_ci(view, repo, *, repository_languages=None):
    """Return a copied CI snapshot with project metadata and exact commit links.

    Related records need an explicit forge repository and full SHA-1/SHA-256
    commit. Session sequence revisions, branch names, cwd and ports are not
    evidence of a revision relationship. No control-plane records are mutated.
    """
    result = copy.deepcopy(view)
    mapping, status, error = _project_mapping()
    result.update(project_mapping_status=status, project_mapping_error=error)
    related = _related_records(repo)
    repository_languages = repository_languages or {}
    by_id, by_name = defaultdict(list), defaultdict(list)
    projects = defaultdict(set)
    for record in result.get("repos", []):
        identities = _identities(record)
        identity = next(iter(identities)) if len(identities)==1 else None
        if identities and not identity:
            record["repository_identity_conflict"] = True
        language = repository_language(record.get("language"))
        language_source = "provider_repository" if language else "unknown"
        if language is None and identity and identity.startswith("github.com/"):
            language = repository_language(repository_languages.get(identity))
            if language:
                language_source = "github_primary_language"
        record.update(language=language, language_source=language_source)
        provider_id = str(record["id"]) if record.get("id") is not None else None
        record.update(repository_id=identity, repository_id_format="canonical-v1", provider_repo_id=provider_id,
                      forge_host=identity.split("/", 1)[0] if identity else None,
                      project_id=mapping.get(identity, identity))
        if provider_id:
            by_id[provider_id].append(record)
        if record.get("repository"):
            by_name[record["repository"]].append(record)
        if identity:
            projects[record["project_id"]].add(identity)
    for group, rows in result.get("pipelines", {}).items():
        for row in rows:
            provider_id = row.get("provider_repo_id", row.get("repo_id"))
            if provider_id is not None:
                candidates = by_id.get(str(provider_id), [])
            elif str(group) in by_id:
                candidates = by_id[str(group)]
            else:
                candidates = by_name.get(row.get("repository") or group, [])
            if row.get("provider_url") is not None:
                try:
                    provider = normalize_provider_url(row["provider_url"])
                    candidates = [candidate for candidate in candidates
                                  if normalize_provider_url(candidate.get("provider_url") or result.get("provider_url")) == provider]
                except ValueError:
                    candidates = []
            record = candidates[0] if len(candidates) == 1 else {}
            identity = record.get("repository_id")
            # Woodpecker pipeline forge_url links to the PR or commit, while
            # repository inventory forge_url identifies the repository itself.
            host = row.get("forge_host") or (identity.split("/", 1)[0] if identity else None)
            link = _forge_link(row.get("forge_url"), host, identity)
            forge_identity = _resolved_path(link, row.get("forge_url"), host, identity)
            context = _repository_page(forge_identity, identity)
            hint = {**row, "forge_url": None if context else row.get("forge_url")}
            if identity and not hint.get("forge_host"):
                hint["forge_host"] = identity.split("/", 1)[0]
            row_identities = _identities(hint, inventory=identity)
            if context:
                row_identities.add(identity)
            linked_commit = _PAGE_COMMIT.search(context or "")
            if linked_commit and linked_commit.group(1).lower() != _commit(row):
                row["commit_identity_conflict"] = True
            advertised = row.get("forge_host")
            host_conflict = advertised not in (None, "") and (not isinstance(advertised, str) or
                _anchored_origin(advertised,identity) != (identity or "").split("/",1)[0])
            if identity and (host_conflict or (row_identities and row_identities != {identity})):
                row["repository_identity_conflict"] = True
            matched_record = record if not row.get("repository_identity_conflict") and (
                not row_identities or row_identities == {identity}) else {}
            row.update(language=matched_record.get("language"),
                       language_source=matched_record.get("language_source", "unknown"))
            if record:
                row.update(repository_id=identity, repository_id_format="canonical-v1", provider_repo_id=record.get("provider_repo_id"),
                           forge_host=record.get("forge_host"), project_id=record.get("project_id"))
            else:
                # Current inventory may not include a retained historical run's
                # repository. Enrichment must not erase its stored identifiers.
                for field in ("repository_id", "provider_repo_id", "forge_host", "project_id"):
                    row.setdefault(field, None)
            key = (identity, _commit(row))
            for field in tuple(row):
                if field.startswith("related_"):
                    del row[field]
            row["related_sessions"] = list(related.get(key, {}).values()) if matched_record and not row.get("commit_identity_conflict") else []
    result["projects"] = [{"project_id": project, "repositories": sorted(identities)}
                          for project, identities in sorted(projects.items())]
    return result


_PULL_REF = re.compile(r"^refs/pull/(\d+)/")


def mark_merged_pull_requests(view, gate_store):
    """Set ``pr_merged`` on each CI run whose pull request the review gate recorded as merged.

    The link is exact: the run's ``refs/pull/<n>/...`` ref and repository against the gate's (repository, number) key. A run
    without such a ref, or with no gate record, is left unmarked, so the flag never claims a merge that was not recorded.
    """
    if gate_store is None:
        return view
    try:
        merged = {(snap.key.repo, snap.key.number) for snap in gate_store.snapshots() if getattr(snap.state, "name", "") == "MERGED"}
    except Exception:  # noqa: BLE001 - an unreadable gate store must not break the CI page
        return view
    if not merged:
        return view
    for rows in view.get("pipelines", {}).values():
        for row in rows:
            match = _PULL_REF.match(str(row.get("ref") or ""))
            if match and (row.get("repository"), int(match.group(1))) in merged:
                row["pr_merged"] = True
    return view

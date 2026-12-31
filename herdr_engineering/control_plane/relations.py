"""Neighbours of one entity (cross-linking design 2026-10-24, step 2).

Use session, parent, service, repository, commit and explicit pull-request references.
The answer carries ids, labels and states only. A source that cannot be read is named in
``partial`` instead of showing an empty list that looks like "none".
"""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import UTC, datetime
from weakref import WeakKeyDictionary

from . import pr_trail, project_links, review_refs, session_commits

KINDS = ("session", "host", "service", "ci", "review", "pr", "project")
CAP = 20
_TEXT = 120
_RUNS = WeakKeyDictionary()  # repo -> (CI version, usable runs, ambiguous runs)


def _text(value, limit=_TEXT):
    if not isinstance(value, str):
        return ""
    value = "".join(ch for ch in value if ch.isprintable())
    return value.strip()[:limit]


class _Collector:
    def __init__(self):
        self.groups = {}
        self.more = {}

    def add(self, group, item):
        bucket = self.groups.setdefault(group, [])
        if any(existing["id"] == item["id"] for existing in bucket):
            return
        if len(bucket) >= CAP:
            self.more[group] = self.more.get(group, 0) + 1
            return
        bucket.append(item)

    def out(self):
        return {g: items for g, items in self.groups.items() if items}


def _item(id_, label, state=None, **extra):
    out = {
        "id": _text(str(id_), 300),
        "label": _text(label) or _text(str(id_)),
        "state": _text(state or "", 40) or None,
    }
    out.update({k: v for k, v in extra.items() if v not in (None, "")})
    return out


def _session_item(s, relation=None):
    label = s.get("display_name") or s.get("agent_role") or s.get("session_id")
    return _item(s["session_id"], label, s.get("status"), relation=relation)


def _ci_id(row):
    return f"{row.get('provider_repo_id') or row.get('repository')}:{row.get('run_number')}"


def _ci_item(row):
    label = f"{_text(str(row.get('repository') or ''))} · run #{row.get('run_number')}"
    return _item(
        _ci_id(row),
        label,
        row.get("state") or row.get("status"),
        repository=_text(str(row.get("repository") or "")),
        branch=_text(str(row.get("branch") or "")),
        run_number=row.get("run_number"),
        repo_filter=_text(str(row.get("provider_repo_id") or row.get("repository") or ""), 200),
    )


def _pr_item(p):
    label = (
        f"{p.get('repository') or 'PR'} #{p.get('number')}"
        if p.get("number") is not None
        else (p.get("repository") or p["pr_id"])
    )
    return _item(
        p["pr_id"],
        label,
        p.get("status"),
        repository=_text(str(p.get("repository") or "")),
        number=p.get("number"),
    )


def _review_item(r):
    return _item(r["review_id"], r.get("reviewer") or "Review", r.get("verdict") or r.get("status"))


def _split_page(link, repositories):
    """Split a normalized web link into its repository and the page below it.

    A forge has no repository below another one, so every page under a known
    repository belongs to it. Without one, only a pull request or commit page
    shows where the repository path ends.
    """
    for repository in repositories:
        if repository and link.startswith(repository + "/"):
            return repository, link[len(repository) + 1 :]
    match = re.fullmatch(
        r"([^/]+/[^/]+/.+?)/((?:-/)?(?:merge_requests|pulls?|commit)/[^/]+(?:/.*)?)", link
    )
    return match.groups() if match else (link, "")


def _same_run(scoped, legacy):
    """Whether an observation without a provider address repeats a provider-scoped one."""
    commit = project_links._commit(scoped)
    return bool(
        scoped.get("provider_url")
        and not legacy.get("provider_url")
        and scoped.get("repository") == legacy.get("repository")
        and commit
        and commit == project_links._commit(legacy)
    )


def _run_context(row):
    """Normalize provider run links before comparing session and PR evidence."""
    run = dict(row)
    numbers = {
        session_commits._pull_number({name: row[name]})
        for name in ("pull_request_number", "pr_number", "ref")
        if row.get(name) is not None
    }
    numbers.discard(None)
    if len(numbers) > 1 or any(
        row.get(name) is not None and session_commits._pull_number({name: row[name]}) is None
        for name in ("pull_request_number", "pr_number")
    ):
        run["repository_identity_conflict"] = True
    elif numbers:
        run["pull_request_number"] = next(iter(numbers))
    qualified = project_links.canonical_repository(row.get("repository_id"))
    advertised = qualified or project_links._identity({**row, "forge_url": None})
    explicit = {
        identity.split("/", 1)[0]
        for field in (
            "forge_url",
            "clone_url",
            "repo_url",
            "repository_url",
            "repository_id",
            "repository",
        )
        if isinstance((value := row.get(field)), str)
        and ("://" in value or "@" in value or value.startswith("//"))
        and (
            identity := project_links.canonical_repository(
                "https:" + value if value.startswith("//") else value
            )
        )
    }
    if len(explicit) > 1:
        run["repository_identity_conflict"] = True
    host = (
        row.get("forge_host")
        or next(iter(explicit), None)
        or (advertised.split("/", 1)[0] if advertised else None)
    )
    if host is not None and (
        not isinstance(host, str) or not re.fullmatch(r"[A-Za-z0-9.-]+(?::[0-9]{1,5})?", host)
    ):
        run["repository_identity_conflict"] = True
        return run
    transport = project_links._identity(
        {key: row.get(key) for key in ("clone_url", "repo_url", "repository_url")}
    )
    url = row.get("forge_url")
    if isinstance(url, str) and url.startswith("//"):
        url = "https:" + url
    elif host and isinstance(url, str) and url.startswith("/"):
        url = f"https://{host}{url}"
    elif host and isinstance(url, str) and "://" not in url and "@" not in url:
        path = row.get("repository")
        if (
            isinstance(path, str)
            and (
                not project_links.canonical_repository(path)
                or (
                    (qualified or transport)
                    and (qualified or transport)
                    == project_links.canonical_repository(f"https://{host}/{path}")
                )
            )
            and (url == path.strip("/") or url.startswith(path.strip("/") + "/"))
        ):
            url = f"https://{host}/{url}"
        elif url.lower().startswith(host.lower() + "/") and url.rstrip("/").count("/") >= 2:
            url = "https://" + url
        elif not project_links.canonical_repository(url) or (
            isinstance(row.get("repository"), str)
            and url.startswith(row["repository"].strip("/") + "/")
        ):
            url = f"https://{host}/{url}"
    link = project_links.canonical_repository(url, forge_host=host)
    if url and not link:
        run["repository_identity_conflict"] = True
    if link:
        paths = [qualified, transport, project_links.canonical_repository(row.get("repository"))]
        if host and isinstance(row.get("repository"), str):
            paths.append(
                project_links.canonical_repository(
                    f"https://{host}/{row['repository'].strip().strip('/')}"
                )
            )
        link, page = _split_page(link, paths)
        reference = re.match(r"(?:-/)?(merge_requests|pulls?|commit)/([^/]+)", page)
        kind, ref = reference.groups() if reference else (None, "")
        sha = project_links._PAGE_COMMIT.search(page)
        if sha:
            commits = {
                project_links._commit({key: row.get(key)})
                for key in ("commit_sha", "commit", "revision")
            }
            commits.discard(None)
            if commits and commits != {sha[1].lower()}:
                run["commit_identity_conflict"] = True
            elif not commits:
                run["commit_sha"] = sha[1].lower()
        elif kind == "commit":
            run["commit_identity_conflict"] = True
        if kind in ("merge_requests", "pull", "pulls"):
            if re.fullmatch("[1-9][0-9]{0,9}", ref):
                if numbers and numbers != {int(ref)}:
                    run["repository_identity_conflict"] = True
                else:
                    run["pull_request_number"] = int(ref)
            elif kind != "pulls":  # "pulls/<name>" is a filtered list, not a reference
                run["repository_identity_conflict"] = True
        run["forge_url"] = "https://" + link
        run["forge_host"] = link.split("/", 1)[0]
        if (
            host
            and project_links.canonical_repository("https://" + host + "/a/b")
            != f"{run['forge_host']}/a/b"
        ):
            run["repository_identity_conflict"] = True
    origin = run.get("forge_host") or host
    evidence = dict(run)
    if origin:
        for key in ("repository", "repository_id", "clone_url", "repo_url", "repository_url"):
            raw = row.get(key)
            if raw in (None, ""):
                continue
            if not isinstance(raw, str):
                run["repository_identity_conflict"] = True
                continue
            raw = raw.strip()
            if (
                key == "repository"
                and (link or transport or qualified)
                and project_links._display_name(raw)
            ):
                continue  # a name for people; the qualified fields settle the identity
            if raw.startswith("//"):
                raw = "https:" + raw
            if "://" not in raw and "@" not in raw:
                relative = f"https://{origin}/" + raw.lstrip("/")
                if key == "repository_id" and project_links.canonical_repository(raw):
                    raw = "https://" + raw
                elif (link or transport or advertised) == project_links.canonical_repository(
                    relative
                ):
                    raw = relative
                elif (
                    key != "repository"
                    and raw.lower().startswith(origin.lower() + "/")
                    and raw.rstrip("/").count("/") >= 2
                ):
                    raw = "https://" + raw
                elif (
                    key == "repository"
                    and row.get("forge_host")
                    and not (link or transport or qualified)
                    and not raw.lower().startswith(origin.lower() + "/")
                ) or not project_links.canonical_repository(raw):
                    raw = relative
            resolved = project_links.canonical_repository(raw)
            if (
                not resolved
                or project_links.canonical_repository(f"https://{origin}/a/b")
                != resolved.split("/", 1)[0] + "/a/b"
            ):
                run["repository_identity_conflict"] = True
            evidence[key] = raw
    identity = project_links._identity(evidence)
    if identity:
        # Keep the explicit origin even when the forge is an internal
        # single-label name. A bare ID could instead denote a subgroup.
        run["repository_id"] = (
            identity if project_links.canonical_repository(identity) else "https://" + identity
        )
    elif origin or project_links._identities(evidence):
        run["repository_identity_conflict"] = True
    else:
        paths = {
            pr_trail._key(row[name])
            for name in ("repository", "repository_id", "repository_url", "repo_url", "clone_url")
            if row.get(name) not in (None, "")
        }
        if len(paths) > 1 or None in paths:
            run["repository_identity_conflict"] = True
    return run


def _pull_context(row):
    if not row.get("url"):
        return _run_context(row)
    pull = _run_context({**row, "forge_url": row["url"]})
    if pull.get("pull_request_number") != row.get("number") or not pull.get("repository_id"):
        pull["repository_identity_conflict"] = True
    return pull


def _session_reference(session):
    persisted = session.get("repository_id")
    if (
        isinstance(persisted, str)
        and "://" not in persisted
        and persisted.count("/") >= 2
        and not project_links.canonical_repository(persisted)
    ):
        session = {**session, "repository_id": "https://" + persisted}
    return session.get("repository_id")


def _pipeline_runs(repo):
    """``(usable, ambiguous)`` retained runs, normalized once per change of the CI records.

    An ID that names runs of two CI providers is ambiguous, and none of its runs is usable.
    """
    version = repo.ci_reports_version()  # read first: a later write only causes another read
    cached = _RUNS.get(repo)
    if cached and cached[0] == version:
        return cached[1:]
    found = defaultdict(list)
    for row in repo.ci_reports()["pipelines"]:
        # Steps and other nested details are no evidence; do not keep a copy of them.
        run = {k: v for k, v in _run_context(row).items() if not isinstance(v, (dict, list))}
        found[_ci_id(row)].append(run)
    usable, ambiguous = [], []
    for same in found.values():
        # An upgrade can leave the old observation of a run next to
        # the new one. Anything less certain stays a collision.
        if len(same) == 2:
            same = next(([a] for a, b in (same, same[::-1]) if _same_run(a, b)), same)
        (usable if len(same) == 1 else ambiguous).extend(same)
    _RUNS[repo] = (version, usable, ambiguous)
    return usable, ambiguous


def _during(session, row):
    """Whether a run may belong to the time of a session.

    A session without a commit of its own reports its base commit, which older runs and
    other agents share. A run or session without a time cannot be excluded this way.
    """
    at = session_commits._time(row.get("created_at"))
    window = session_commits._window(session, datetime.now(UTC))
    return at is None or window is None or window[0] <= at <= window[2]


def _repo_match(session, row):
    identity = project_links._identity({**session, "repository_id": _session_reference(session)})
    sha = project_links._commit({"commit_sha": session.get("commit_sha")})
    return bool(
        identity
        and sha
        and project_links.canonical_repository(row.get("repository_id")) == identity
        and project_links._commit(row) == sha
        and not row.get("repository_identity_conflict")
        and not row.get("commit_identity_conflict")
        and _during(session, row)
    )


def related(repo, kind, entity_id, *, now_llm=True):
    """``None`` for an unknown entity, else ``{kind, id, relations, more, partial}``."""
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {', '.join(KINDS)}")
    if not isinstance(entity_id, str) or not entity_id or len(entity_id) > 300:
        raise ValueError("id is required")
    partial = []
    c = _Collector()

    try:
        sessions = repo.list_sessions()
    except Exception:  # noqa: BLE001 - one unreadable source must not hide the others
        sessions, partial = [], partial + ["sessions"]
    by_session = {s["session_id"]: s for s in sessions}

    def optional(name, read):
        try:
            return read()
        except Exception:  # noqa: BLE001 - preserve independently readable sources
            partial.append(name)
            return []

    def name_ci(affected):
        """Name CI when an ambiguous run would have been part of this answer."""
        if affected and "ci" not in partial:
            partial.append("ci")

    def llm(**flt):
        if not now_llm:
            return None
        try:
            groups = repo.llm_stats("24h", "all", source="llm-proxy", **flt)["groups"]
            problems = repo.llm_errors("24h", **flt)["problems"]
        except Exception:  # noqa: BLE001
            if "llm" not in partial:
                partial.append("llm")
            return None
        g = groups[0] if groups else None
        return {
            "requests": g["requests"] if g else 0,
            "tokens_out": g["tokens"]["output"] if g else 0,
            "problems": sum(p.get("count", 0) for p in problems),
        }

    if kind in ("session", "ci", "review", "pr", "project"):
        reviews = optional("reviews", repo.list_reviews)
        pulls = optional(
            "pull_requests", lambda: [_pull_context(p) for p in repo.list_pull_requests()]
        )
        try:
            runs, ambiguous_runs = _pipeline_runs(repo)
        except Exception:  # noqa: BLE001
            runs, ambiguous_runs = [], []
            partial.append("ci")
        origins = defaultdict(set)
        missing = set(partial)
        for record in [*sessions, *reviews, *pulls, *runs, *ambiguous_runs]:
            ref = pr_trail._key(
                (
                    _session_reference(record)
                    if "session_id" in record and record.get("repository_id")
                    else record.get("repository_id")
                )
                or record.get("repository")
            )
            if ref and ref[0]:
                origins[ref[1]].add(ref[0])

        def matches(left, right):
            a, b = pr_trail._key(left), pr_trail._key(right)
            return bool(
                a
                and b
                and (
                    a[0]
                    and b[0]
                    or (
                        not missing
                        and len(origins[a[1]]) <= 1
                        and (not (a[0] or b[0]) or (a[0] or b[0]) in origins[a[1]])
                    )
                )
                and review_refs.same_repository(left, right)
            )

        def review_matches_run(review, run):
            repository = review.get("repository")
            if repository and not matches(
                repository, run.get("repository_id") or run.get("repository")
            ):
                return False
            number = session_commits._pull_number(review)
            return number is None or number == session_commits._pull_number(run)

        def linked(record, pr):
            if (
                pr.get("repository_identity_conflict")
                or record.get("repository_identity_conflict")
                or record.get("commit_identity_conflict")
            ):
                return False
            number = session_commits._pull_number(record)
            return (
                number is not None
                and type(pr.get("number")) is int
                and pr["number"] == number
                and matches(
                    record.get("repository_id") or record.get("repository"),
                    pr.get("repository_id") or pr.get("repository"),
                )
            )

    extra = {}
    if kind == "session":
        s = by_session.get(entity_id)
        if s is None:
            return None
        if s.get("host_id"):
            c.add("host", _item(s["host_id"], s["host_id"]))
        for other in sessions:
            if other["session_id"] == entity_id:
                continue
            if other.get("parent_session_id") == entity_id:
                c.add("agents", _session_item(other, "child"))
            elif other["session_id"] == s.get("parent_session_id"):
                c.add("agents", _session_item(other, "parent"))
        try:
            for svc in repo.list_services():
                if svc.get("session_id") == entity_id:
                    c.add(
                        "service",
                        _item(
                            svc["service_id"],
                            svc.get("service_name") or svc["service_id"],
                            svc.get("status"),
                        ),
                    )
        except Exception:  # noqa: BLE001
            partial.append("services")
        own_runs = [row for row in runs if _repo_match(s, row)]
        name_ci(any(_repo_match(s, row) for row in ambiguous_runs))
        own_reviews = [r for r in reviews if r.get("session_id") == entity_id]
        for row in own_runs:
            c.add("ci", _ci_item(row))
        for r in own_reviews:
            c.add("review", _review_item(r))
        for p in pulls:
            if any(linked(record, p) for record in (*own_runs, *own_reviews)):
                c.add("pr", _pr_item(p))
        extra["llm"] = llm(session=entity_id)
    elif kind == "host":
        host = repo.get_host(entity_id)
        if host is None:
            return None
        for s in sessions:
            if s.get("host_id") == host["host_id"]:
                c.add("agents", _session_item(s))
        try:
            for svc in repo.list_services():
                if svc.get("host_id") == host["host_id"]:
                    c.add(
                        "service",
                        _item(
                            svc["service_id"],
                            svc.get("service_name") or svc["service_id"],
                            svc.get("status"),
                        ),
                    )
        except Exception:  # noqa: BLE001
            partial.append("services")
    elif kind == "service":
        svc = repo.get_service(entity_id)
        if svc is None:
            return None
        if svc.get("host_id"):
            c.add("host", _item(svc["host_id"], svc["host_id"]))
        s = by_session.get(svc.get("session_id"))
        if s is not None:
            c.add("agents", _session_item(s))
    elif kind == "ci":
        row = next((r for r in runs if _ci_id(r) == entity_id), None)
        if row is None:
            if not any(_ci_id(r) == entity_id for r in ambiguous_runs):
                return None
            name_ci(True)
            row = {}  # known, but nothing says which of the runs is meant
        by_agent = defaultdict(list)
        for review in reviews:
            if isinstance(review.get("session_id"), str):
                by_agent[review["session_id"]].append(review)
        for s in sessions:
            if _repo_match(s, row):
                c.add("agents", _session_item(s))
                for review in by_agent[s["session_id"]]:
                    if review_matches_run(review, row):
                        c.add("review", _review_item(review))
                if s.get("host_id") and row.get("host_id") == s["host_id"]:
                    c.add("host", _item(s["host_id"], s["host_id"]))
        for p in pulls:
            if linked(row, p):
                c.add("pr", _pr_item(p))
    elif kind == "review":
        r = repo.get_review(entity_id)
        if r is None:
            return None
        if r.get("session_id") in by_session:
            c.add("agents", _session_item(by_session[r["session_id"]]))
        for pr in pulls:
            if linked(r, pr):
                c.add("pr", _pr_item(pr))
        if r.get("session_id") in by_session:
            s = by_session[r["session_id"]]

            def reviewed(row):
                return _repo_match(s, row) and review_matches_run(r, row)

            for row in filter(reviewed, runs):
                c.add("ci", _ci_item(row))
            name_ci(any(map(reviewed, ambiguous_runs)))
    elif kind == "pr":
        p = repo.get_pull_request(entity_id)
        if p is None:
            return None
        p = _pull_context(p)
        for review in reviews:
            if linked(review, p):
                c.add("review", _review_item(review))
                if review.get("session_id") in by_session:
                    c.add("agents", _session_item(by_session[review["session_id"]]))
        for row in runs:
            if linked(row, p):
                c.add("ci", _ci_item(row))
                for s in sessions:
                    if _repo_match(s, row):
                        c.add("agents", _session_item(s))
        name_ci(any(linked(row, p) for row in ambiguous_runs))
    else:  # project: the repository id
        mine = [s for s in sessions if s.get("repository_id") == entity_id]

        project = _session_reference(mine[0]) if mine else entity_id

        def belongs(record):
            return not record.get("repository_identity_conflict") and matches(
                record.get("repository_id") or record.get("repository"), project
            )

        numbered = [
            r
            for r in runs
            if r.get("provider_repo_id") is not None and str(r["provider_repo_id"]) == entity_id
        ]
        # Runs recorded before an upgrade have no provider address. They are
        # kept while their repository agrees with the others.
        providers = {r["provider_url"] for r in numbered if r.get("provider_url")}
        paths = {r.get("repository_id") or r.get("repository") for r in numbered}
        if numbered and (
            len(providers) > 1
            or any(str(r.get("provider_repo_id")) == entity_id for r in ambiguous_runs)
            or any(r.get("repository_identity_conflict") for r in numbered)
            or (len(paths) > 1 and not all(matches(next(iter(paths)), path) for path in paths))
        ):
            return None
        rows = numbered or [r for r in runs if belongs(r)]
        name_ci(any(belongs(r) for r in ambiguous_runs))
        prs = [p for p in pulls if belongs(p)]
        project_reviews = [r for r in reviews if belongs(r)]
        if not (mine or rows or prs or project_reviews):
            return None
        for s in mine:
            c.add("agents", _session_item(s))
        for row in rows:
            c.add("ci", _ci_item(row))
        for p in prs:
            c.add("pr", _pr_item(p))
        for review in project_reviews:
            c.add("review", _review_item(review))

    out = {
        "kind": kind,
        "id": entity_id,
        "relations": c.out(),
        "more": c.more,
        "partial": sorted(set(partial)),
    }
    if extra.get("llm") is not None:
        out["relations"]["llm"] = extra["llm"]
    return out

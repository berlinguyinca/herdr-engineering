#!/usr/bin/env python3
"""Look at a website the way a user would, and fail loudly when it is broken.

Crawls same-origin pages reachable from START (links, nav, buttons with href), and for each
page records HTTP status, console errors, failed sub-requests (>=400), page title and
visible text length, and takes a desktop and a phone screenshot. With --reference it crawls
the reference site too and writes side-by-side pairs for visual comparison.

Exit status: 0 only when every page is 2xx, no console errors, no failed requests,
no page is near-empty, and no discovered link lands on a different path/origin (login page etc.). 2 = defects found. 3 = Playwright/Chromium missing (never a
silent "safe fallback": install it with `python3 -m pip install playwright && python3 -m
playwright install chromium`).

Usage: crawl.py START_URL OUT_DIR [--reference REF_URL] [--routes /a /b ...] [--max-pages 30]
"""
import argparse
import hashlib
import json
import os
import re
import sys
from urllib.parse import urljoin, urlparse

VIEWPORTS = {"desktop": (1440, 900), "phone": (390, 844)}


def slug(url):
    """Readable, unique file stem: path slug plus a short hash of the full URL (query and host included)."""
    p = urlparse(url)
    readable = re.sub(r"[^A-Za-z0-9._-]+", "_", (p.path.strip("/") or "index") + ("_" + p.query if p.query else ""))[:60]
    return f"{readable}-{hashlib.sha256(url.encode()).hexdigest()[:8]}"


def required_urls(start, routes):
    """Absolute URLs (fragments kept: hash-based SPA routes) that must always be visited: the start page and every --routes entry."""
    return list(dict.fromkeys(urljoin(start, r) for r in [start, *routes]))


def landing_mismatch(requested, final):
    """True when navigation ended on another origin or path than requested (one trailing slash and the
    fragment/query are ignored). Used for explicitly required routes, which must load where they say."""
    a, b = urlparse(requested), urlparse(final)
    norm = lambda path: (path.rstrip("/") or "/")  # noqa: E731
    # a required hash route (/#/settings) is identified by its fragment too
    frag = (a.fragment == b.fragment) if a.fragment else True
    return (a.scheme, a.netloc, norm(a.path)) != (b.scheme, b.netloc, norm(b.path)) or not frag


def may_visit(url, seen, required, max_pages):
    """Required routes are always visited; discovered pages only while under the page cap."""
    return url not in seen and (url in required or len(seen) < max_pages)


def _page_key(url):
    """The page a URL names, as the browser normalises it: no fragment, empty path is "/", host case-folded."""
    p = urlparse(url)
    return p.scheme.lower(), p.netloc.lower(), p.path or "/", p.query


def redirect_defect(url, final_url, start_url):
    """A discovered link that lands on another page of the same origin. The start page may legitimately
    redirect, and another origin is already reported by defects() ("navigation ended on another origin")."""
    if _page_key(url) == _page_key(start_url) or urlparse(final_url).netloc != urlparse(url).netloc:
        return False
    return landing_mismatch(url, final_url)


def crawl(browser, start, out, max_pages, routes=()):
    os.makedirs(out, exist_ok=True)
    host = urlparse(start).netloc
    required = set(required_urls(start, routes))
    seen, queue, pages, skipped = set(), required_urls(start, routes), [], []
    start_url = required_urls(start, routes)[0]
    explicit = set(required_urls(start, routes)[1:])  # --routes entries (the start page may legitimately redirect)
    while queue:
        url = queue.pop(0)  # discovered links are already fragment-free; required routes keep theirs (hash routes)
        if url in seen:
            continue
        if not may_visit(url, seen, required, max_pages):
            if url not in skipped:
                skipped.append(url)
            continue
        seen.add(url)
        rec = dict(url=url, status=None, phone_status=None, console_errors=[], failed_requests=[], errors=[],
                   title="", text_chars=0, phone_text_chars=None, shots={})
        for vp, (w, h) in VIEWPORTS.items():
            tag = "" if vp == "desktop" else f"[{vp}] "
            ctx = browser.new_context(viewport={"width": w, "height": h})
            pg = ctx.new_page()
            pg.on("console", lambda m, t=tag: rec["console_errors"].append(t + m.text[:300]) if m.type == "error" else None)
            pg.on("pageerror", lambda e, t=tag: rec["console_errors"].append(f"{t}pageerror: {str(e)[:300]}"))
            pg.on("response", lambda r, t=tag: rec["failed_requests"].append(f"{t}{r.status} {r.url}") if r.status >= 400 else None)
            pg.on("requestfailed", lambda r, t=tag: rec["failed_requests"].append(f"{t}FAILED {r.url}"))
            try:
                resp = pg.goto(url, wait_until="networkidle", timeout=45000)
                status = resp.status if resp else None
                rec["final_url" if vp == "desktop" else "phone_final_url"] = pg.url
                if url not in explicit and pg.url.split("#")[0] != url.split("#")[0]:
                    rec.setdefault("redirects", []).append(dict(viewport=vp, url=url, final_url=pg.url, mismatch=redirect_defect(url, pg.url, start_url)))
                if url in explicit and landing_mismatch(url, pg.url):
                    rec["errors"].append(f"{tag}required route redirected to {pg.url}")
                # Links are collected on both viewports: a phone-only nav (hamburger menu) must be crawled too.
                for link in pg.eval_on_selector_all("a[href]", "els => els.map(e => e.href)"):
                    link = link.split("#")[0]
                    if urlparse(link).netloc == host and urlparse(link).scheme in ("http", "https"):
                        queue.append(link)
                if vp == "desktop":
                    rec["status"] = status
                    rec["title"] = pg.title()
                    rec["text_chars"] = len(pg.inner_text("body").strip())
                else:
                    rec["phone_status"] = status
                    rec["phone_text_chars"] = len(pg.inner_text("body").strip())
            except Exception as e:
                msg = f"ERROR {type(e).__name__}: {str(e)[:200]}"
                if vp == "desktop":
                    rec["status"] = msg
                else:
                    rec["phone_status"] = msg
                rec["errors"].append(f"{tag}navigation {msg}")
            try:
                path = f"{out}/{slug(url)}.{vp}.png"
                pg.screenshot(path=path, full_page=True)
                rec["shots"][vp] = path
            except Exception as e:
                rec["errors"].append(f"{tag}screenshot {type(e).__name__}: {str(e)[:200]}")
            ctx.close()
        rec["failed_requests"] = sorted(set(rec["failed_requests"]))
        pages.append(rec)
    return pages, [u for u in skipped if u not in seen]


def defects(pages):
    out = []
    for p in pages:
        for key, label in (("final_url", ""), ("phone_final_url", " (phone)")):
            fu = p.get(key)
            if fu and urlparse(fu).netloc != urlparse(p["url"]).netloc:
                out.append(f"{p['url']}: navigation ended on another origin{label}: {fu}")
        if not (isinstance(p["status"], int) and 200 <= p["status"] < 300):
            out.append(f"{p['url']}: status {p['status']}")
        ps = p.get("phone_status")
        if ps is not None and not (isinstance(ps, int) and 200 <= ps < 300):
            out.append(f"{p['url']}: phone status {ps}")
        pt = p.get("phone_text_chars")
        if isinstance(ps, int) and ps < 300 and pt is not None and pt < 40:
            out.append(f"{p['url']}: page is near-empty on the phone viewport ({pt} chars)")
        for e in p.get("errors", []):
            out.append(f"{p['url']}: {e}")
        for r in p.get("redirects", []):  # a discovered link that lands on another path/origin is a broken link, not a note
            if r.get("mismatch"):
                vp = "" if r.get("viewport", "desktop") == "desktop" else f" ({r['viewport']})"
                out.append(f"{p['url']}: discovered link redirected to a different page{vp}: {r['final_url']}")
        if p["console_errors"]:
            out.append(f"{p['url']}: {len(p['console_errors'])} console error(s): {p['console_errors'][0]}")
        if p["failed_requests"]:
            out.append(f"{p['url']}: failed requests: {', '.join(p['failed_requests'][:3])}")
        if isinstance(p["status"], int) and p["status"] < 300 and p["text_chars"] < 40:
            out.append(f"{p['url']}: page is near-empty ({p['text_chars']} chars)")
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("start"); ap.add_argument("out")
    ap.add_argument("--reference"); ap.add_argument("--max-pages", type=int, default=30)
    ap.add_argument("--routes", nargs="*", default=[], help="paths the spec requires, visited even if no link points at them (SPA routes, removed nav)")
    a = ap.parse_args()
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("FATAL: playwright is not installed. Install it; do not skip visual verification.", file=sys.stderr)
        sys.exit(3)
    with sync_playwright() as p:
        try:
            b = p.chromium.launch()
        except Exception as e:
            print(f"FATAL: chromium did not launch ({e}). Run `python3 -m playwright install chromium`.", file=sys.stderr)
            sys.exit(3)
        site, skipped = crawl(b, a.start, f"{a.out}/site", a.max_pages, a.routes)
        ref = crawl(b, a.reference, f"{a.out}/reference", a.max_pages)[0] if a.reference else None
        b.close()
    d = defects(site)
    redirects = [r for x in site for r in x.get("redirects", [])]
    report = dict(start=a.start, redirects=redirects, pages=site, defects=d, skipped_by_page_cap=skipped, max_pages=a.max_pages, reference=ref)
    if ref is not None:
        rp = {urlparse(r["url"]).path for r in ref}
        sp = {urlparse(s["url"]).path for s in site}
        report["routes_in_reference_missing_here"] = sorted(rp - sp)
    json.dump(report, open(f"{a.out}/report.json", "w"), indent=1)
    for pg in site:
        print(f"{pg['status']!s:>5}  {pg['url']}  console_errors={len(pg['console_errors'])} failed={len(pg['failed_requests'])}")
    if ref is not None:
        print(f"reference pages: {len(ref)}; routes missing here: {report['routes_in_reference_missing_here']}")
    print(f"\nscreenshots: {a.out}/site/*.png" + (f" and {a.out}/reference/*.png" if ref else ""))
    for rd in redirects:  # trailing-slash redirects are benign (WARN only); any other landing is also listed under DEFECTS
        print(f"WARN  {rd['url']} redirected to {rd['final_url']}" + ("" if rd["viewport"] == "desktop" else f" ({rd['viewport']})"))
    if skipped:
        print(f"\nWARNING: {len(skipped)} discovered page(s) NOT visited because of --max-pages {a.max_pages} (raise it or list them in --routes):")
        for u in skipped[:20]:
            print(" -", u)
    if d:
        print(f"\nDEFECTS ({len(d)}):")
        for x in d:
            print(" -", x)
        sys.exit(2)
    print("\nno mechanical defects. You still have to LOOK at the screenshots (see SKILL.md step 3).")


if __name__ == "__main__":
    main()

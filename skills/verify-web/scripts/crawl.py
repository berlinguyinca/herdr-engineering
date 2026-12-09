#!/usr/bin/env python3
"""Look at a website the way a user would, and fail loudly when it is broken.

Crawls same-origin pages reachable from START (links, nav, buttons with href), and for each
page records HTTP status, console errors, failed sub-requests (>=400), page title and
visible text length, and takes a desktop and a phone screenshot. With --reference it crawls
the reference site too and writes side-by-side pairs for visual comparison.

Exit status: 0 only when every page is 2xx, no console errors, no failed requests,
and no page is near-empty. 2 = defects found. 3 = Playwright/Chromium missing (never a
silent "safe fallback": install it with `python3 -m pip install playwright && python3 -m
playwright install chromium`).

Usage: crawl.py START_URL OUT_DIR [--reference REF_URL] [--routes /a /b ...] [--max-pages 30]
"""
import argparse
import json
import os
import sys
from urllib.parse import urljoin, urlparse

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("FATAL: playwright is not installed. Install it; do not skip visual verification.", file=sys.stderr)
    sys.exit(3)

VIEWPORTS = {"desktop": (1440, 900), "phone": (390, 844)}


def slug(url):
    p = urlparse(url)
    return ((p.path.strip("/") or "index") + ("_" + p.query if p.query else "")).replace("/", "_")[:80]


def crawl(browser, start, out, max_pages, routes=()):
    os.makedirs(out, exist_ok=True)
    host = urlparse(start).netloc
    seen, queue, pages = set(), [start] + [urljoin(start, r) for r in routes], []
    while queue and len(seen) < max_pages:
        url = queue.pop(0).split("#")[0]
        if url in seen:
            continue
        seen.add(url)
        rec = dict(url=url, status=None, console_errors=[], failed_requests=[], title="", text_chars=0, shots={})
        for vp, (w, h) in VIEWPORTS.items():
            ctx = browser.new_context(viewport={"width": w, "height": h})
            pg = ctx.new_page()
            if vp == "desktop":
                pg.on("console", lambda m: rec["console_errors"].append(m.text[:300]) if m.type == "error" else None)
                pg.on("pageerror", lambda e: rec["console_errors"].append(f"pageerror: {str(e)[:300]}"))
                pg.on("response", lambda r: rec["failed_requests"].append(f"{r.status} {r.url}") if r.status >= 400 else None)
                pg.on("requestfailed", lambda r: rec["failed_requests"].append(f"FAILED {r.url}"))
            try:
                resp = pg.goto(url, wait_until="networkidle", timeout=45000)
                if vp == "desktop":
                    rec["status"] = resp.status if resp else None
                    rec["title"] = pg.title()
                    rec["text_chars"] = len(pg.inner_text("body").strip())
                    links = pg.eval_on_selector_all("a[href]", "els => els.map(e => e.href)")
                    for link in links:
                        if urlparse(link).netloc == host and urlparse(link).scheme in ("http", "https"):
                            queue.append(link)
                path = f"{out}/{slug(url)}.{vp}.png"
                pg.screenshot(path=path, full_page=True)
                rec["shots"][vp] = path
            except Exception as e:
                if vp == "desktop":
                    rec["status"] = f"ERROR {type(e).__name__}: {str(e)[:200]}"
            ctx.close()
        rec["failed_requests"] = sorted(set(rec["failed_requests"]))
        pages.append(rec)
    return pages


def defects(pages):
    out = []
    for p in pages:
        if not (isinstance(p["status"], int) and 200 <= p["status"] < 300):
            out.append(f"{p['url']}: status {p['status']}")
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
    with sync_playwright() as p:
        try:
            b = p.chromium.launch()
        except Exception as e:
            print(f"FATAL: chromium did not launch ({e}). Run `python3 -m playwright install chromium`.", file=sys.stderr)
            sys.exit(3)
        site = crawl(b, a.start, f"{a.out}/site", a.max_pages, a.routes)
        ref = crawl(b, a.reference, f"{a.out}/reference", a.max_pages) if a.reference else None
        b.close()
    d = defects(site)
    report = dict(start=a.start, pages=site, defects=d, reference=ref)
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
    if d:
        print(f"\nDEFECTS ({len(d)}):")
        for x in d:
            print(" -", x)
        sys.exit(2)
    print("\nno mechanical defects. You still have to LOOK at the screenshots (see SKILL.md step 3).")


if __name__ == "__main__":
    main()

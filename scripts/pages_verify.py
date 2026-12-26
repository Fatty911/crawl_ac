#!/usr/bin/env python3
"""Verify actual browser responses, published rows, sorting and interactive filters."""
import argparse
from collections import Counter
import json
import os
from pathlib import Path
import re

try:
    from scripts.prepare_cnb_pages import site_url, verify_body
    from scripts.prepare_pages_payload import ASSETS, MANIFEST, check_quality, require_valid, validate_site
except ModuleNotFoundError:
    from prepare_cnb_pages import site_url, verify_body
    from prepare_pages_payload import ASSETS, MANIFEST, check_quality, require_valid, validate_site

BASE_URL = "https://ac.jiucai.eu.org"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")

def rendered(page, total, expected):
    """Walk the actual pages so a stale counter cannot pass for complete rows."""
    counts = page.locator("#result-count").evaluate("e => [Number(e.dataset.total), Number(e.dataset.matched)]")
    if counts != [total, len(expected)]:
        raise ValueError(f"displayed total/matched {counts} != expected {[total, len(expected)]}")
    seen = []
    for offset in range(0, max(1, len(expected)), 50):
        rows = page.locator("#table-body tr[data-identity]").evaluate_all("rows => rows.map(r => r.dataset.identity)")
        if len(rows) != min(50, len(expected) - offset):
            raise ValueError("unexpected page length")
        seen.extend(rows)
        if len(seen) < len(expected):
            page.locator("#next-page").click()
    if len(seen) != len(expected) or set(seen) != set(expected):
        raise ValueError("rendered identities differ from the published selection")
    return seen


def check_filters(page, items, checks):
    by_id = {i["identity_key"]: i for i in items}
    total = len(items)
    preferred = {key for key, item in by_id.items() if item["throttle_type"] == "电子膨胀阀"} or set(by_id)
    checks["default_matches"] = len(rendered(page, total, preferred))
    page.locator("#clear-all").click()
    before = rendered(page, total, by_id)
    checks["cleared_matches"] = len(before)

    # Click a nontrivial chip and verify the exact retained identities.
    for field in ("hp", "throttle_type", "brand"):
        counts = Counter(i.get(field) for i in items if i.get(field))
        value = next((v for v, n in counts.items() if v != "未知" and n < total), None)
        if value is None:
            continue
        if field == "brand":
            page.locator("#common-panel summary").click()
        chip = page.locator(f'.chip[data-key="{field}"][data-value="{value}"]')
        chip.click()
        expected = {key for key, item in by_id.items() if item.get(field) == value}
        checks["filter"] = {"field": field, "value": value, "matches": len(rendered(page, total, expected))}
        break
    else:
        # Homogeneous catalogues can still demonstrate a genuine empty selection.
        page.locator("#global-search").fill("__no_matching_ac_model__")
        rendered(page, total, set())
        checks["filter"] = {"field": "search", "matches": 0}

    page.locator("#clear-all").click()
    page.locator("#prefer-sources").uncheck()
    page.locator("#table-head th[data-key=hp]").click()
    if page.locator("#table-head th[data-key=hp]").get_attribute("aria-sort") != "ascending":
        raise ValueError("horsepower column did not switch to ascending order")
    after = rendered(page, total, by_id)
    hp = [by_id[key].get("hp") for key in after if by_id[key].get("hp")]
    values = [float(re.search(r"[\d.]+", v)[0]) + {"大": 0.1, "小": -0.1}.get(v[0], 0) for v in hp]
    checks["sort_hp_first"] = hp[:6]
    checks["sort_changed"] = before != after
    if values != sorted(values):
        raise ValueError("horsepower sort is not ascending")
    page.locator("#reset-all").click()
    rendered(page, total, preferred)


def inspect(page, url, expected, expected_count, checks):
    base = site_url(url)
    responses = {}
    errors = checks["console_errors"] = []
    page.on("console", lambda m: errors.append(m.text[:150]) if m.type == "error" else None)
    page.on("pageerror", lambda e: errors.append("[PAGEERROR] " + str(e)[:200]))
    page.on("response", lambda r: responses.update({r.url.split("?")[0]: r}))
    page.set_default_timeout(10000)
    page.goto(base, wait_until="load", timeout=60000)
    page.locator("#result-count[data-total]").wait_for(timeout=30000)
    if page.url != base:
        raise ValueError(f"unexpected Pages destination: {page.url}")
    response = page.request.get(base + MANIFEST, headers={"Cache-Control": "no-cache"}, max_redirects=0)
    if not response.ok or (expected is not None and response.body() != expected):
        raise ValueError("live manifest does not match the staged site")
    manifest = response.json()
    if set(manifest.get("assets", {})) != ASSETS:
        raise ValueError("missing public asset inventory")
    for name in sorted(ASSETS):
        target = base + ("" if name == "index.html" else name)
        response = responses.get(target)
        if not response or not response.ok:
            raise ValueError(f"missing or stale browser asset: {name}")
        try:
            mode = verify_body(base, name, response.body(), manifest["assets"][name])
        except ValueError as exc:
            raise ValueError(f"missing or stale browser asset: {name}") from exc
        checks.setdefault("verification", {})[name] = mode
    payload = responses[base + "data/latest.json"].json()
    require_valid(payload)
    total = len(payload["items"])
    checks["manifest_rowCount"] = manifest["rowCount"]
    if total != manifest["rowCount"] or (expected_count and total != expected_count):
        raise ValueError("live payload count does not match manifest or expected count")
    checks["rows_rendered"] = page.locator("#table-body tr[data-identity]").count()
    for selector in ("#table-scrollbar", "#sticky-header", "#table-head th"):
        if not page.locator(selector).count():
            raise ValueError("missing DOM element: " + selector)
    check_quality(payload["items"], checks)
    check_filters(page, payload["items"], checks)
    if any(error.startswith("[PAGEERROR]") for error in errors):
        raise ValueError("browser script error")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--url", action="append")
    parser.add_argument("--site", type=Path)
    parser.add_argument("--expected-count", type=int, default=0)
    parser.add_argument("--proxy")
    args = parser.parse_args()
    from playwright.sync_api import sync_playwright
    expected = None
    if args.site:
        validate_site(args.site)
        expected = (args.site / MANIFEST).read_bytes()
    sites = {}
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        for url in args.url or [os.getenv("PAGES_VERIFY_URL", BASE_URL)]:
            entry = sites[url] = {"ok": False, "checks": {}}
            ctx = browser.new_context(user_agent=UA, locale="zh-CN", viewport={"width": 1366, "height": 768},
                                      proxy={"server": args.proxy} if args.proxy else None)
            try:
                inspect(ctx.new_page(), url, expected, args.expected_count, entry["checks"])
                entry["ok"] = True
            except Exception as exc:
                entry["error"] = str(exc)[:500]
            finally:
                ctx.close()
        browser.close()

    ok = all(entry["ok"] for entry in sites.values())
    report = {"ok": ok, "sites": sites}
    if len(sites) == 1:
        report["checks"] = next(iter(sites.values()))["checks"]
    encoded = json.dumps(report, ensure_ascii=False, indent=2)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(encoded, encoding="utf-8")
    print(encoded)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

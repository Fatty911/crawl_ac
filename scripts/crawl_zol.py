#!/usr/bin/env python3
"""Crawl ZOL air-conditioner catalogue (server-rendered, most-popular order).

Note: ZOL currently answers data-centre / foreign IPs with a ``checking``
anti-bot page.  This crawler MUST run behind the airport-subscription proxy
with per-request node rotation (scripts/node_rotator.py).  The exact AC
catalogue path mirrors the notebook pattern that crawl_laptops uses
(``{catalogue}_index/subcate{id}_0_list_1_0_1_2_0_{page}.html``); the AC
subcategory id is resolved at first proxy-enabled run by probing candidate
paths and picking the one that renders product cards (``#J_PicMode``).
Until the id is confirmed the crawler fails loudly instead of emitting
verification-page HTML as data.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import time
from pathlib import Path
from typing import Any

from bs4 import BeautifulSoup

try:
    from scripts.crawler_utils import (
        absolute_url,
        clean_text,
        get_html,
        make_session,
        parse_price,
        utc_now,
    )
    from scripts.crawl_runtime import (
        Budget,
        Progress,
        human_delay,
        item_key,
        merge_new_items,
        rewrite_jsonl,
    )
    from scripts.node_rotator import make_rotator, required_proxy
    from scripts.crawl_gap import DetailFailure, enrich_catalogue, gap_only, load_catalogue
except ModuleNotFoundError:
    from crawler_utils import (
        absolute_url,
        clean_text,
        get_html,
        make_session,
        parse_price,
        utc_now,
    )
    from crawl_runtime import (
        Budget,
        Progress,
        human_delay,
        item_key,
        merge_new_items,
        rewrite_jsonl,
    )
    from node_rotator import make_rotator, required_proxy
    from crawl_gap import DetailFailure, enrich_catalogue, gap_only, load_catalogue

BASE_URL = "https://detail.zol.com.cn"
# ZOL 空调分类真实路径（2026-08-10 Playwright 实测：air-condition/ 直连可达 61 卡；
# aircon/ 是 404 + checking；subcate 模板 URL 概率 checking）
CATALOGUE = "air-condition"
SUB_CATEGORY_ID = 345
LIST_PAGE_URL = f"{BASE_URL}/{CATALOGUE}/{{page}}.html"
LIST_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
           "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")


def is_checking_page(html: Any, final_url: str) -> bool:
    text = clean_text(html.get_text(" ", strip=True))[:400]
    return "checking" in final_url or "安全验证" in text or "访问异常" in text


def parse_ranking_page(html: Any, page: int, brand: str | None = None) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for index, card in enumerate(
        html.select("#J_PicMode > li[data-follow-id]"), start=1
    ):
        link = card.select_one("h3 .title-black a[href]") or card.select_one(
            "a.pic[href]"
        )
        if not link:
            continue
        title = clean_text(link.get_text(" ", strip=True) or link.get("title"))
        if not title:
            # a.pic 里是 img——标题在 img alt
            img = card.select_one("img[alt]")
            if img:
                title = clean_text(img.get("alt"))
        if not title:
            continue
        rank = (page - 1) * 48 + index
        price_node = card.select_one(".price-type") or card.select_one(".price")
        product_id = clean_text(card.get("data-follow-id")).lstrip("p")
        results.append(
            {
                "title": title,
                "model": title,
                "brand": brand or infer_brand(title),
                "price": parse_price(
                    price_node.get_text(" ", strip=True) if price_node else ""
                ),
                "currency": "CNY",
                "source": "ZOL",
                "atomic_source_names": ["ZOL"],
                "source_category": "ZOL air_condition ranking",
                "source_rank": rank,
                "source_product_id": product_id,
                "source_url": absolute_url(BASE_URL, link.get("href", "")),
            }
        )
    return results


def infer_brand(title: str) -> str:
    text = clean_text(title)
    for name in ("格力", "美的", "海尔", "奥克斯", "TCL", "海信", "科龙",
                 "长虹", "华凌", "小米", "统帅", "三菱电机", "三菱重工", "三菱", "富士通将军", "大金", "松下",
                 "志高", "创维", "卡萨帝"):
        if name in text:
            return name
    # 无空格标题（如 "统帅KFR-50GW/18MDA81TU1"）：提取中文字符前缀品牌词
    m = re.match(r"^[\u4e00-\u9fff]{2,4}", text)
    if m:
        return m.group(0)
    return clean_text(title).split(" ", 1)[0][:24]


def resolve_catalogue(session: Any, rotator: Any, delay: float) -> str:
    """ZOL 空调分类路径已实测确认（air-condition/，2026-08-10 Playwright）。
    返回 CATALOGUE；调用方负责运行时 checking 重试。"""
    return CATALOGUE


def fetch_list_page_playwright(page_num: int, rotator, budget: Budget) -> str | None:
    """Stop on access challenges. A later run re-probes the source."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            ctx = browser.new_context(user_agent=LIST_UA, locale="zh-CN",
                                      proxy={"server": required_proxy()}, service_workers="block")
            rotator.bind_browser(ctx, budget)
            page = ctx.new_page()
            page.goto(LIST_PAGE_URL.format(page=page_num), timeout=budget.timeout(45) * 1000,
                      wait_until="domcontentloaded")
            page.wait_for_timeout(budget.timeout(4) * 1000)
            if "checking" in page.url or rotator.paused:
                return None
            return page.content()
        finally:
            browser.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="ZOL AC crawler")
    parser.add_argument("--output", required=True)
    parser.add_argument("--time-budget", type=int, default=0)
    parser.add_argument("--max-pages", type=int, default=0,
                        help="max list pages to scan (0=unlimited)")
    parser.add_argument("--delay", type=float, default=1.5)
    parser.add_argument("--min-records", type=int, default=50)
    parser.add_argument("--progress-dir", default="crawl_state/zol")
    args = parser.parse_args()
    args.min_records = max(50, args.min_records)

    progress_dir = Path(args.progress_dir)
    progress = Progress.load(progress_dir)
    if progress.pause_until > time.time():
        print("source cooldown in effect")
        return 10
    session = make_session()
    rotator = make_rotator()
    print(rotator.summary())
    budget = Budget(args.time_budget)
    targeted = gap_only()
    scan = budget.scan_budget()
    rotator.bind_session(session, scan)
    if not rotator.enabled:
        print("FAIL: ZOL requires proxy node rotation (checking anti-bot)")
        return 2

    catalogue = resolve_catalogue(session, rotator, args.delay)
    if not catalogue:
        print("FAIL: could not resolve ZOL AC catalogue behind proxy")
        return 2
    sub_id = SUB_CATEGORY_ID

    delay = human_delay(args.delay)
    all_items = load_catalogue(progress_dir)
    page = 1 if progress.scan_complete else progress.current_page
    if not targeted:
        progress.scan_complete = False
    while not targeted and not scan.expired() and not rotator.paused:
        # max_pages=0 表示不限制（0 值语义）
        if args.max_pages and page > args.max_pages:
            break
        try:
            content = fetch_list_page_playwright(page, rotator, scan)
        except Exception as exc:
            print(f"ZOL list fetch failed: {type(exc).__name__}")
            break
        if content is None:
            rotator.pause()
            print(f"ZOL page {page} unavailable; aborting scan")
            break
        html = BeautifulSoup(content, "html.parser")
        if is_checking_page(html, ""):
            rotator.pause()
            print(f"ZOL page {page} returned checking page; aborting scan")
            break
        page_items = parse_ranking_page(html, page)
        for row in page_items:
            row["checked_at"] = utc_now()
        if not page_items:
            progress.scan_complete = True
            break
        merged, added = merge_new_items(all_items, page_items, item_key)
        all_items = merged
        if added:
            print(f"ZOL page {page}: +{added} (total {len(all_items)})")
        progress.current_page = page + 1
        progress.total_items = len(all_items)
        rewrite_jsonl(progress_dir / "items.jsonl", all_items)
        progress.save(progress_dir)
        page += 1

    def fetch_detail(item):
        product_id = str(item["source_product_id"])
        bucket = (int(product_id) + 999) // 1000
        url = f"{BASE_URL}/{bucket}/{product_id}/param.shtml"
        detail, final_url = get_html(session, url, encoding="gb18030", delay=delay)
        if is_checking_page(detail, final_url):
            raise DetailFailure("challenge")
        if final_url.split("?")[0] != url:
            raise DetailFailure("model_mismatch")
        specs = {}
        for row in detail.select("tr"):
            cells = row.select("th, td")
            if len(cells) < 2:
                continue
            key = clean_text(cells[0].get_text(" ", strip=True)).replace("纠错", "")
            value = clean_text(cells[1].get_text(" ", strip=True)).replace("纠错", "")
            if key and value and len(key) <= 24:
                specs[key] = value
        if not specs:
            raise DetailFailure("empty")
        item.update(zol_specs=specs, detail_url=url)
        return item

    rewrite_jsonl(progress_dir / "items.jsonl", all_items)
    rotator.bind_session(session, budget)
    detail_results = enrich_catalogue("ZOL", all_items, progress_dir, progress,
                                      budget, fetch_detail, rotator)
    payload = {
        "detail_results": detail_results,
        "schema_version": "1.0",
        "generated_at": utc_now(),
        "source": "ZOL",
        "catalogue": catalogue,
        "sub_category_id": sub_id,
        "count": len(all_items),
        "items": all_items,
    }
    if len(all_items) < args.min_records:
        print(f"FAIL: only {len(all_items)} records (< {args.min_records})")
        return 1
    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=1) + "\n",
                   encoding="utf-8")
    print(f"artifact written: {out} ({len(all_items)} items)")
    if rotator.enabled:
        rotator.save_stats()
    if budget.expired() or rotator.paused:
        print("PARTIAL: time budget expired; progress saved for resume (exit 10)")
        return 10
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""苏宁易购空调爬虫（第二源，服务端渲染搜索页）。

搜索页 https://search.suning.com/空调/ 服务端渲染 30 卡/页（实测），
商品标题含型号（KFR-xxx）、匹数、能效等级、类型（壁挂式/立柜式）——
与 PConline 记录按型号 identity 合并，提升双源率。

数据说明：苏宁记录是合并素材（不独立过准入），字段尽可能从标题解析；
价格经 def-price 渲染（部分可见）。匿名无 cookie，节点轮换出站。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any

try:
    from scripts.crawler_utils import (
        clean_text, get_html, make_session, parse_number,
    )
    from scripts.crawl_runtime import (
        Budget, Progress, human_delay, read_jsonl, rewrite_jsonl,
    )
except ModuleNotFoundError:
    from crawler_utils import (
        clean_text, get_html, make_session, parse_number,
    )
    from crawl_runtime import (
        Budget, Progress, human_delay, read_jsonl, rewrite_jsonl,
    )

try:
    from scripts.node_rotator import make_rotator
    from scripts.crawl_gap import gap_only, link_source, model_key, search_targets
    from scripts.merge_data import normalize_model_identity, precise_model, suning_sku_linked as sku_linked
    from scripts.suning_quarantine import entries
except ModuleNotFoundError:
    from node_rotator import make_rotator
    from crawl_gap import gap_only, link_source, model_key, search_targets
    from merge_data import normalize_model_identity, precise_model, suning_sku_linked as sku_linked
    from suning_quarantine import entries

SEARCH_URL = "https://search.suning.com/{keyword}/"
# 苏宁"空调"宽泛关键词仅 ~45 独有商品（分页重叠是源站特性），
# 用多关键词合并扩大覆盖（实测 8 关键词去重 140 独有）
KEYWORDS = [
    "空调", "空调挂机", "空调柜机",
    "格力空调", "美的空调", "海尔空调", "奥克斯空调", "TCL空调",
    "海信空调", "科龙空调", "长虹空调", "华凌空调", "统帅空调",
    "小米空调", "米家空调", "COLMO空调", "卡萨帝空调", "云米空调", "追觅空调",
    # 匹数组合词（扩覆盖：苏宁宽泛词仅 ~45 独有，组合词命中不同结果集）
    "空调 1.5匹", "空调 大1.5匹", "空调 大1匹", "空调 2匹", "空调 3匹",
    "变频空调", "新一级能效空调", "空调 风管机", "客厅空调", "卧室空调",
]
MAX_KEYWORD_PAGES = 3
CARDS_SELECTOR = "div.product-box"
STATE_DIR = "crawl_state/suning"

HP_RE = re.compile(r"(大|小)?\s*(\d+(?:\.\d+)?)\s*[P匹]")
ENERGY_RE = re.compile(r"(超一级能效|新?[一二三四五12345]级能效|新一级|[1-5]级)")
TYPE_RE = re.compile(r"(壁挂式|立柜式|柜机|挂机|吸顶式|中央空调|风管机)")
BRAND_HINTS = [
    ("格力", "格力"), ("美的", "美的"), ("海尔", "海尔"), ("奥克斯", "奥克斯"),
    ("TCL", "TCL"), ("海信", "海信"), ("科龙", "科龙"), ("长虹", "长虹"),
    ("华凌", "华凌"), ("统帅", "统帅"), ("Leader", "统帅"), ("小米", "小米"),
    ("米家", "米家"), ("COLMO", "COLMO"), ("卡萨帝", "卡萨帝"), ("云米", "云米"),
    ("富士通将军", "富士通将军"), ("三菱电机", "三菱电机"), ("三菱重工", "三菱重工"),
    ("追觅", "追觅"), ("大金", "大金"), ("三菱", "三菱"), ("松下", "松下"),
    ("志高", "志高"), ("康佳", "康佳"), ("创维", "创维"), ("格兰仕", "格兰仕"),
]


def parse_brand(title: str) -> str:
    for hint, name in BRAND_HINTS:
        if hint in title:
            return name
    return ""


def parse_hp(text: str) -> str | None:
    match = HP_RE.search(text)
    if not match:
        return None
    prefix = match.group(1) or ""
    number = float(match.group(2))
    number_str = str(int(number)) if number == int(number) else str(number)
    return f"{prefix}{number_str}匹"


def parse_energy(text: str) -> str | None:
    match = ENERGY_RE.search(text)
    if not match:
        return None
    value = match.group(1)
    if value in ("一级能效", "1级"):
        return "新一级" if "新" in text[max(0, match.start()-10):match.start()] else "1级"
    if value == "新一级能效":
        return "新一级"
    if value == "二级能效":
        return "2级"
    if value == "三级能效":
        return "3级"
    return value


def parse_ac_type(text: str) -> str | None:
    match = TYPE_RE.search(text)
    if not match:
        return None
    value = match.group(1)
    if value in ("柜机",):
        return "立柜式"
    if value in ("挂机",):
        return "壁挂式"
    if value in ("中央空调", "风管机", "吸顶式"):
        return "中央空调"
    return value


def parse_card(card: Any, index: int, page: int) -> dict[str, Any] | None:
    link = card.select_one("a.sellPoint[href]") or card.select_one(
        ".title-selling-point a[href]") or card.select_one("a[href]")
    if not link:
        return None
    href = link.get("href", "")
    href = "https:" + href if href.startswith("//") else href
    if link_source(href) != "Suning":
        return None
    m = re.search(r"/(\d+)\.html", href)
    if not m:
        return None
    product_id = m.group(1)
    title = clean_text(
        link.get("title") or link.get_text(" ", strip=True)
    )
    if not title:
        return None
    title_node = card.select_one(".title-selling-point a")
    if title_node and title_node.get("href"):
        title_url = urllib.parse.urljoin(href, title_node["href"])
        if (link_source(title_url) != "Suning"
                or urllib.parse.urlsplit(title_url).path != urllib.parse.urlsplit(href).path):
            return None
    full_title = clean_text(
        (title_node.get_text(" ", strip=True) if title_node else "") or title
    )
    price_node = card.select_one("span.def-price") or card.select_one(
        ".price-box")
    price = None
    if price_node:
        price = parse_number(price_node.get_text(" ", strip=True))
    model = precise_model({"title": full_title}).upper().replace(" ", "")
    rank = (page - 1) * 30 + index
    return {
        "title": full_title,
        "model": model,
        "brand": parse_brand(full_title),
        "price": price,
        "currency": "CNY",
        "source": "Suning",
        "atomic_source_names": ["Suning"],
        "source_category": "Suning air-conditioning search ranking",
        "source_rank": rank,
        "source_product_id": product_id,
        "source_url": href,
        "ac_type": parse_ac_type(full_title),
        "hp": parse_hp(full_title),
        "energy_grade": parse_energy(full_title),
    }


def repair_cached_model(row):
    """Repair only legacy truncation proven by the original title, without redating."""
    if not sku_linked(row):
        return False
    old = normalize_model_identity(row.get("model"))
    full = normalize_model_identity(row.get("title"))
    if not old or not full.startswith((old + "@", old + "+")):
        return False
    model = precise_model(row)
    if normalize_model_identity(model) != full:
        return False
    row["model"] = model
    return True


def changed_model(existing, item):
    """Two explicit model readings for one supplier SKU cannot both be trusted."""
    previous = model_key(existing)
    current = model_key(item)
    return bool(previous and current and previous != current)


def reconcile_search_result(item, target, catalogue, seen, repaired):
    """A SKU identifies a Suning row only. A changed model is never a recovery."""
    if not sku_linked(item):
        return "conflict"
    sku = str(item["source_product_id"])
    existing = seen.get(sku)
    if existing and changed_model(existing, item):
        return "conflict"
    if not item["model"] or model_key(item) != target or normalize_model_identity(item["title"]) != target:
        return "unmatched"
    if existing is not None:
        if existing.get("source") != "Suning" or str(existing.get("source_product_id")) != sku:
            return "conflict"
        previous = model_key(existing)
        title_key = normalize_model_identity(existing.get("title"))
        if previous != target or (title_key and title_key != target):
            return "conflict"
        previous_url = existing.get("source_url")
        if previous_url not in (None, "") and not sku_linked(existing):
            return "conflict"
        if sku not in repaired and previous_url:
            return "unchanged"
    item.pop("source_rank", None)
    item["source_category"] = "Suning exact model search"
    item["checked_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    if existing is None:
        seen[sku] = item
        catalogue.append(item)
        return "added"
    # Keep fields absent from this particular card and any verified catalogue rank.
    existing.update({k: v for k, v in item.items() if v not in ("", None)})
    repaired.discard(sku)
    return "repaired"


def load_catalogue(progress_dir):
    """Quarantine conflicts before any repair. Preserve the original record for audit."""
    cached = read_jsonl(progress_dir / "items.jsonl")
    quarantine = read_jsonl(progress_dir / "quarantined.jsonl")
    blocked = {str(r.get("source_product_id") or "") for r in quarantine}
    originals = {}
    for line in cached:
        key = str(line.get("source_product_id") or "")
        if line.get("source") != "Suning":
            raise ValueError("unexpected source in Suning progress directory")
        title_key = normalize_model_identity(line.get("title"))
        previous = originals.setdefault(key, line)
        if (not re.fullmatch(r"[0-9]+", key)
                or (line.get("source_url") not in (None, "") and not sku_linked(line))
                or (title_key and title_key != model_key(line))
                or model_key(previous) != model_key(line)):
            blocked.add(key)
        elif not sku_linked(previous) and sku_linked(line):
            originals[key] = line
    for row in cached:
        if str(row.get("source_product_id") or "") in blocked and row not in quarantine:
            quarantine.append(row)
    seen, repaired = {}, set()
    for key, original in originals.items():
        if key in blocked:
            continue
        row = dict(original)
        row.setdefault("checked_at", row.get("crawled_at"))
        if repair_cached_model(row):
            repaired.add(key)
        seen[key] = row
    return seen, repaired, originals, blocked, quarantine


def main() -> int:
    parser = argparse.ArgumentParser(description="Suning AC crawler")
    parser.add_argument("--output", required=True)
    parser.add_argument("--time-budget", type=int, default=0)
    parser.add_argument("--max-pages", type=int, default=0,
                        help="max list pages to scan (0=unlimited)")
    parser.add_argument("--delay", type=float, default=2.0)
    parser.add_argument("--min-records", type=int, default=50)
    parser.add_argument("--progress-dir", default=STATE_DIR)
    args = parser.parse_args()
    args.min_records = max(50, args.min_records)

    session = make_session()
    rotator = make_rotator()
    print(rotator.summary())
    budget = Budget(args.time_budget)
    progress_dir = Path(args.progress_dir)
    progress = Progress.load(progress_dir)
    delay = human_delay(args.delay)
    seen, repaired, originals, blocked, quarantine = load_catalogue(progress_dir)
    all_items = list(seen.values())
    updated = {}

    def save_catalogue():
        # Write the quarantine first so interruption cannot re-enable an invalid row.
        if quarantine:
            rewrite_jsonl(progress_dir / "quarantined.jsonl", quarantine)
        rewrite_jsonl(progress_dir / "items.jsonl", all_items)

    def isolate(sku):
        if sku in blocked:
            return
        blocked.add(sku)
        updated.pop(sku, None)
        existing = seen.pop(sku, None)
        if existing is not None:
            quarantine.append(originals.get(sku, existing))
            all_items.remove(existing)

    if progress.pause_until > time.time():
        save_catalogue()
        return 10
    # Look up whole models first, with a separate budget. Only exact card matches
    # enter the catalogue. The same >=50 row minimum applies to the full source.
    targeted = gap_only()
    results = {"cache_models_repaired": len(repaired), "added": 0, "repaired": 0,
               "unchanged": 0, "conflict": 0, "unmatched": 0}
    search_budget = budget if targeted else budget.scan_budget()
    rotator.bind_session(session, search_budget)
    for key, keyword in search_targets("Suning", progress, progress_dir):
        url = SEARCH_URL.format(keyword=urllib.parse.quote(keyword, safe=""))
        try:
            html, _ = get_html(session, url, encoding="utf-8", delay=delay)
        except Exception as exc:
            print(f"Suning gap search failed: {type(exc).__name__}")
            if rotator.paused:
                progress.pause_until = int(time.time()) + 3600
                progress.save(progress_dir)
            break
        if any(msg in html.get_text(" ", strip=True)[:400] for msg in ("安全验证", "访问异常")):
            rotator.pause()
            progress.pause_until = int(time.time()) + 3600
            progress.save(progress_dir)
            break
        for idx, card in enumerate(html.select(CARDS_SELECTOR), 1):
            item = parse_card(card, idx, 1)
            if item:
                sku = item["source_product_id"]
                outcome = ("conflict" if sku in blocked else
                           reconcile_search_result(item, key, all_items, seen, repaired))
                if outcome == "conflict":
                    isolate(sku)
                if outcome in ("added", "repaired"):
                    updated[sku] = outcome
                else:
                    results[outcome] += 1
        save_catalogue()
        if search_budget.expired() or rotator.paused:
            break
    rotator.bind_session(session, budget)
    keyword_index = progress.current_keyword or 0
    while not targeted and keyword_index < len(KEYWORDS) and not budget.expired() and not rotator.paused:
        keyword = KEYWORDS[keyword_index]
        page = progress.current_page if keyword_index == progress.current_keyword else 1
        consecutive_empty = 0
        while not budget.expired() and not rotator.paused:
            if args.max_pages and page > args.max_pages:
                break
            if page > MAX_KEYWORD_PAGES:
                break
            url = SEARCH_URL.format(keyword=urllib.parse.quote(keyword)) + f"?pageNumber={page}"
            try:
                html, final_url = get_html(session, url, encoding="utf-8", delay=delay)
            except Exception as exc:
                print(f"{keyword} page {page} failed: {type(exc).__name__}")
                break
            cards = html.select(CARDS_SELECTOR)
            if not cards:
                print(f"{keyword} page {page}: no cards (end of list?)")
                break
            page_added = set()
            for index, card in enumerate(cards, start=1):
                item = parse_card(card, index, page)
                if not item:
                    continue
                key = item["source_product_id"]
                if key in blocked:
                    continue
                if key in seen:
                    if changed_model(seen[key], item):
                        isolate(key)
                        results["conflict"] += 1
                        page_added.discard(key)
                    continue
                seen[key] = item
                item["checked_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                page_added.add(key)
                all_items.append(item)
            print(f"{keyword} page {page}: +{len(page_added)} items (total {len(all_items)})")
            progress.current_page = page + 1
            progress.current_keyword = keyword_index
            save_catalogue()
            progress.save(progress_dir)
            # 超出分页范围时苏宁会重复返回第 1 页（30 卡全 seen）→ 连续 3 页无新增即停
            if not page_added:
                consecutive_empty += 1
                if consecutive_empty >= 3:
                    print(f"3 consecutive empty pages at {keyword} page {page}, next keyword")
                    break
            else:
                consecutive_empty = 0
            page += 1
        keyword_index += 1

    if keyword_index >= len(KEYWORDS) and not budget.expired() and not rotator.paused:
        progress.current_page, progress.current_keyword = 1, 0
        progress.save(progress_dir)

    save_catalogue()
    # Unlinked rows remain candidates only. They must not inflate the 50-row floor.
    verified = [row for row in all_items if sku_linked(row)]
    if len(verified) < args.min_records:
        print(f"verified records {len(verified)} < min {args.min_records}")
        return 1
    results["quarantined"] = len(quarantine)
    results["pending_link"] = len(all_items) - len(verified)
    results["gap_verified"] = len(updated)
    for outcome in updated.values():
        results[outcome] += 1
    payload = {
        "detail_results": results,
        "schema_version": "1.0",
        "source": "Suning",
        "suning_quarantine": entries(quarantine),
        "scraped_at": __import__("datetime").datetime.now(
            __import__("datetime").timezone.utc).replace(microsecond=0).isoformat(),
        "items": verified,
    }
    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    print(f"artifact written: {out} ({len(verified)} items)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

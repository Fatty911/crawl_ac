"""Bounded detail refresh for JD, ZOL and PConline using their own catalogues."""

from __future__ import annotations

import json
import os
import re
import time
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit

try:
    from scripts.analyze_single_source import link_source, model_key
    from scripts.crawl_runtime import append_jsonl, item_key, read_jsonl, rewrite_jsonl
except ModuleNotFoundError:
    from analyze_single_source import link_source, model_key
    from crawl_runtime import append_jsonl, item_key, read_jsonl, rewrite_jsonl


class DetailFailure(Exception):
    """Known invalid response. Do not persist arbitrary exception text or URLs."""


def gap_only():
    active = os.environ.get("AC_GAP_ONLY") == "1"
    if active and not os.environ.get("AC_GAP_PLAN"):
        raise ValueError("AC_GAP_ONLY requires AC_GAP_PLAN")
    return active


def load_catalogue(directory):
    # Details override list rows. Later verified versions supersede old failures.
    by_id = {}
    for filename in ("items.jsonl", "enriched.jsonl"):
        for row in read_jsonl(directory / filename):
            if key := item_key(row):
                # A newly generated file is not proof of a fresh observation.
                row.setdefault("checked_at", row.get("crawled_at"))
                by_id[key] = row
    return list(by_id.values())


def gap_order(source):
    filename = os.environ.get("AC_GAP_PLAN")
    if not filename:
        return {}
    report = json.loads(Path(filename).read_text(encoding="utf-8"))
    if report.get("schema") != 1 or not isinstance(report.get("gaps"), list):
        raise ValueError("invalid AC_GAP_PLAN")
    # The report supplies priorities, never destination URLs or source-local IDs.
    return {r["identity_key"]: n for n, r in enumerate(report["gaps"])
            if source in r["missing_sources"] and r["identity_key"]
            and model_key({"model": r["identity_key"]}) == r["identity_key"]}


def search_targets(source, progress, directory, now=time.time):
    """Reserve a slot before yielding. Only canonical full models become searches."""
    quota = max(0, int(os.environ.get("AC_GAP_HOURLY_LIMIT", "24")))
    order = gap_order(source)
    for key in sorted(order, key=lambda k: (progress.search_after.get(k, 0), order[k])):
        stamp = int(now())
        progress.gap_attempts = [t for t in progress.gap_attempts if t > stamp - 3600]
        if progress.pause_until > stamp or len(progress.gap_attempts) >= quota:
            break
        if progress.search_after.get(key, 0) > stamp:
            continue
        progress.gap_attempts.append(stamp)
        progress.search_after[key] = stamp + 24 * 3600
        progress.save(directory)
        yield key, re.sub(r"^(KFRD?|KFD?)", r"\1-", key.upper())


def map_detail_specs(row, specs):
    """Extract explicit AC readings. Generic energy ratios are not APF."""
    for name in ("产品型号", "型号", "商品型号"):
        model = specs.get(name)
        key = model_key({"model": model})
        if not key:
            continue
        if model_key(row) and key != model_key(row):
            raise DetailFailure("model_mismatch")
        row["model"] = row["model_raw"] = model.strip()
    for label, field in (("空调类型", "ac_type"), ("变频/定频", "inverter"), ("是否变频", "inverter"),
                         ("空调匹数", "hp"), ("能效等级", "energy_grade"), ("制冷剂", "refrigerant"),
                         ("系列名称", "series"), ("冷暖类型", "cool_heat_type"), ("电源性能", "power_spec"),
                         ("机身颜色", "color"), ("扫风方式", "swing_mode"), ("室内机质量", "indoor_weight"),
                         ("室外机质量", "outdoor_weight"), ("APF", "apf"), ("全年能源消耗率(APF)", "apf")):
        raw = str(specs.get(label) or "").strip()
        if not raw:
            continue
        value = raw
        if field == "ac_type":
            value = {"壁挂式空调": "壁挂式", "立柜式空调": "立柜式", "挂式空调": "壁挂式", "柜式空调": "立柜式", "挂机": "壁挂式",
                     "柜机": "立柜式"}.get(raw, raw)
        elif field == "inverter":
            value = {"变频": True, "全直流变频": True, "直流变频": True, "定频": False, "非变频": False}.get(raw)
        if value is not None:
            row[field] = value
            row[field + "_raw"] = raw
    return row


def has_detail(source, row):
    if link_source(row.get("detail_url")) != source:
        return False
    local_id = str(row.get("source_product_id") or "")
    path = urlsplit(row["detail_url"]).path
    if not local_id.isdecimal() or not path.endswith({
        "JD": f"/{local_id}.html",
        "ZOL": f"/{local_id}/param.shtml",
        "PConline": f"/{local_id}_detail.html",
    }[source]):
        return False
    if source == "PConline":
        return bool((row.get("evidence") or {}).get("detail_specs") == row["detail_url"]
                    and any(row.get(k) for k in ("model_raw", "apf_raw", "energy_grade_raw")))
    specs = row.get(source.lower() + "_specs")
    return isinstance(specs, dict) and any(str(v or "").strip() for v in specs.values())


def _reason(error):
    status = getattr(getattr(error, "response", None), "status_code", 0)
    if status == 429:
        return "limited"
    if status in (401, 402, 403, 451):
        return "denied"
    if isinstance(error, DetailFailure):
        return str(error)
    if "timeout" in type(error).__name__.lower():
        return "timeout"
    return "transport"


def enrich_catalogue(source, rows, directory, progress, budget, fetch, rotator, *, now=time.time):
    """Commit detail bytes before the success cursor. Replay interrupted writes safely."""
    order = gap_order(source)
    quota = max(0, int(os.environ.get("AC_GAP_HOURLY_LIMIT", "24")))
    targeted = gap_only()
    counts = Counter(gap_verified=0)
    # Only successes actually present on disk count. Older crawlers recorded failed
    # requests as processed, and a cursor alone cannot prove a detail was saved.
    done = set()
    for row in rows:
        if not has_detail(source, row):
            continue
        if source in ("JD", "ZOL"):
            try:
                row.update(map_detail_specs(dict(row), row[source.lower() + "_specs"]))
            except DetailFailure:
                row.pop("detail_url", None)
                row.pop(source.lower() + "_specs", None)
                continue
        done.add(item_key(row))
    progress.processed_ids = sorted(done)
    progress.total_items = len(rows)
    progress.save(directory)
    ranked = [(order.get(model_key(r)), r) for r in rows]
    # A permanently unavailable first page must not starve the tail every day.
    ranked.sort(key=lambda pair: (pair[0] is None, progress.search_after.get(model_key(pair[1]), 0),
                                  pair[0] or 0))
    for rank, row in ranked:
        stamp = int(now())
        if budget.expired() or progress.pause_until > stamp or rotator.paused:
            counts["paused"] += 1
            break
        key = item_key(row)
        if targeted and rank is None:
            continue
        if not key or not row.get("source_product_id") or (key in done and rank is None):
            continue
        failure = progress.failures.get(key, {})
        if stamp < failure.get("retry_after", 0):
            counts["cooldown"] += 1
            continue
        if rank is not None:
            identity = model_key(row)
            if progress.search_after.get(identity, 0) > stamp:
                counts["gap_cooldown"] += 1
                continue
            progress.gap_attempts = [t for t in progress.gap_attempts if t > stamp - 3600]
            if len(progress.gap_attempts) >= quota:
                counts["deferred"] += 1
                continue
            progress.gap_attempts.append(stamp)
            progress.search_after[identity] = stamp + 86400
            progress.save(directory)
            counts["gap_attempted"] += 1
        try:
            pending = dict(row)
            for field in ("detail_url", "evidence", "jd_specs", "zol_specs", "checked_at"):
                pending.pop(field, None)
            # Never re-date a reading that was absent on the refreshed detail.
            for field in ("apf", "inverter", "ac_type", "hp", "energy_grade", "refrigerant",
                          "series", "cool_heat_type", "power_spec", "color", "swing_mode",
                          "indoor_weight", "outdoor_weight", "air_flow", "cooling_capacity", "cooling_power",
                          "heating_capacity", "heating_power", "indoor_noise", "outdoor_noise", "launch_date",
                          "area", "control_mode", "indoor_size", "outdoor_size"):
                pending.pop(field, None)
                pending.pop(field + "_raw", None)
            candidate = fetch(pending)
            if not has_detail(source, candidate):
                raise DetailFailure("empty")
            if source in ("JD", "ZOL"):
                map_detail_specs(candidate, candidate[source.lower() + "_specs"])
            if model_key(row) and model_key(candidate) != model_key(row):
                raise DetailFailure("model_mismatch")
        except Exception as error:
            if budget.expired():
                break
            reason = _reason(error)
            attempts = failure.get("attempts", 0) + 1
            cooldown = 86400 if reason in ("denied", "model_mismatch") else 3600 if reason in (
                "limited", "challenge", "empty") else 600
            if attempts >= 3:
                cooldown = max(cooldown, 86400)
            progress.failures[key] = dict(reason=reason, attempts=attempts, retry_after=stamp + cooldown)
            if reason in ("limited", "denied", "challenge"):
                progress.pause_until = stamp + cooldown
                rotator.pause()
            counts[reason] += 1
        else:
            candidate["checked_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(stamp))
            append_jsonl(directory / "enriched.jsonl", candidate)
            row.clear()
            row.update(candidate)
            done.add(key)
            progress.processed_ids = sorted(done)
            progress.failures.pop(key, None)
            counts["verified"] += 1
            if rank is not None:
                counts["gap_verified"] += 1
        progress.save(directory)
    rewrite_jsonl(directory / "enriched.jsonl", [r for r in rows if item_key(r) in done])
    print(f"{source} detail results: {dict(counts)}, verified total={len(done)}, pending={len(rows) - len(done)}")
    return dict(counts)

#!/usr/bin/env python3
"""Merge crawler outputs, deduplicate AC model identities, enforce publication rules.

Publication gate (fail closed, per user's buying guide):
- ac_type must be 壁挂式 or 立柜式 (central/mobile AC never published);
- inverter must be True (定频 rejected);
- APF must meet the tier minimum: 壁挂式 → >= 5.0 (preferred >= 5.3),
  立柜式 → >= 4.2 (preferred >= 4.5); unknown APF fails closed.
- 节流装置 (throttle_type) and 铜管排数 (coil_rows) are NOT hard gates but
  every published record must carry the field (unknown allowed, UI marks it);
  the frontend can filter by them.
"""

from __future__ import annotations

import argparse
import json
import re
import math
from urllib.parse import urlsplit
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

if __package__:
    from . import suning_quarantine as quarantine
else:
    import suning_quarantine as quarantine


SOURCE_ALIASES = {
    "zol": "ZOL",
    "中关村": "ZOL",
    "中关村在线": "ZOL",
    "detail.zol.com.cn": "ZOL",
    "jd": "JD",
    "jd.com": "JD",
    "京东": "JD",
    "京东商城": "JD",
    "京东自营": "JD",
    "pconline": "PConline",
    "太平洋电脑网": "PConline",
    "太平洋": "PConline",
    "product.pconline.com.cn": "PConline",
}

BRAND_ALIASES = {
    "gree": "格力",
    "midea": "美的",
    "haier": "海尔",
    "aux": "奥克斯",
    "tcl": "TCL",
    "hisense": "海信",
    "kelon": "科龙",
    "changhong": "长虹",
    "wahin": "华凌",
    "华凌": "华凌",
    "leader": "统帅",
    "统帅": "统帅",
    "xiaomi": "小米",
    "米家": "小米",
    "daikin": "大金",
    "mitsubishi electric": "三菱电机",
    "mitsubishi heavy industries": "三菱重工",
    "mitsubishi": "三菱",
    "富士通将军": "富士通将军",
    "panasonic": "松下",
    "chigo": "志高",
    "skyworth": "创维",
    "konka": "康佳",
    "Leader": "统帅",
    "LEADER": "统帅",
    "TONG SHUAI": "统帅",
    "Tongshuai": "统帅",
    "Colmo": "COLMO",
    "Wahin": "华凌",
    "KELON": "科龙",
    "Kelon": "科龙",
    "卡萨帝": "卡萨帝",
    "CASARTE": "卡萨帝",
}

# 型号变体中的 @、+、括号及连写 B1 都可能区分产品。只折叠独立的 B1 标记，B2、B3 可能是 APF 不同的实际机型。
AC_MODEL_PATTERN = re.compile(
    r"(KFRD?|KFD?)\s*-?\s*(\d{2,3})\s*([A-Z]{1,6})\s*/\s*"
    r"([A-Z0-9()@+._-]+(?:套机[A-Z0-9]+)?)", re.I | re.ASCII,
)


def _model_token(text: Any) -> str:
    """Strip title punctuation once, without deleting balanced parentheses in the model."""
    original = unicodedata.normalize("NFKC", str(text or "")).replace("−", "-")
    match = AC_MODEL_PATTERN.search(original)
    if not match:
        return ""
    token = match.group().rstrip(".-")
    if token.endswith("(") and re.match(r"[\u4e00-\u9fff]", original[match.end():]):
        token = token[:-1]
    while token.endswith(")") and token.count(")") > token.count("("):
        token = token[:-1]
    if token.count("(") != token.count(")") or token.endswith(("@", "+")):
        return ""
    return token


def normalize_model_identity(text: Any) -> str:
    match = AC_MODEL_PATTERN.fullmatch(_model_token(text))
    if not match:
        return ""
    head, size, kind, variant = match.groups()
    variant = re.sub(r"(?:[-+]B1|\(B1\))$", "", variant.rstrip(".-"), flags=re.I)
    if not re.search("[A-Za-z0-9]", variant) or len(variant) > 64:
        return ""
    return f"{head}{size}{kind}/{variant}".lower()


def precise_model(row: dict) -> str:
    """Restore only an unambiguous continuation of a truncated catalogue model."""
    model = row.get("model")
    raw = row.get("model_raw")
    if (not normalize_model_identity(model) or model == row.get("identity_key")) and normalize_model_identity(raw):
        model = raw
    base = normalize_model_identity(model)
    title = unicodedata.normalize("NFKC", str(row.get("title") or "")).replace("−", "-")
    matches = list(AC_MODEL_PATTERN.finditer(title))
    if len(matches) == 1:
        full = normalize_model_identity(title)
        if full and (not base or full.startswith((base + "@", base + "+", base + "套机"))):
            return _model_token(title)
    return _model_token(model) if base else ""


def identity_of(row: dict) -> str:
    return normalize_model_identity(precise_model(row))


def parse_hp(value: Any) -> float | None:
    """'1.5匹' -> 1.5 ; '大1.5匹' -> 1.5 ; '3匹' -> 3.0"""
    text = str(value or "")
    match = re.search(r"(\d+(?:\.\d+)?)\s*匹", text)
    if match:
        return float(match.group(1))
    if "两匹" in text or "二匹" in text:
        return 2.0
    return None


def _clean(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


BRAND_KEYS = {k.casefold(): v for k, v in BRAND_ALIASES.items()}


def normalize_brand(value: Any) -> str:
    """品牌别名归一化 + 污染串清洗（brand 被标题污染如 '统帅KFR-50GW/18MDA81TU1'）。
    精确匹配优先；否则子串提取品牌词；再否则取中文字符前缀。"""
    text = _clean(value)
    if not text:
        return ""
    if text.casefold() in BRAND_KEYS:
        return BRAND_KEYS[text.casefold()]
    for key, alias in BRAND_ALIASES.items():
        if len(key) > 1 and key in text:
            return alias
    # 中文字符前缀（品牌词通常 2-4 个中文字符开头）
    m = re.match(r"^[\u4e00-\u9fff]{2,4}", text)
    if m:
        return m.group(0)
    return text


# 品牌别名（英文/变体 → 中文统一名）——统一在文件头 BRAND_ALIASES（勿重复定义）


# AI 自发现沉淀的同义词映射（Synonym Discovery workflow 写入，勿手改）
SYNONYM_MAPS: dict[str, dict[str, str]] = {
    "energy_grade": {
        "1级": "新一级",
        "一级能效": "新一级",
        "新一级能效": "新一级",
    },
}


def normalize_hp(value: Any) -> str:
    """归并匹数写法：'1.5P'->'1.5匹'、'3.0P'->'3匹'、'大1.0P'->'大1匹'。

    保留大/小前缀（选购语义不同）；无法识别的返回原值。
    """
    text = _clean(value)
    if not text:
        return ""
    prefix = ""
    rest = text
    for p in ("大", "小"):
        if rest.startswith(p):
            prefix = p
            rest = rest[1:]
            break
    match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*(?:HP|P|匹)?\s*", rest, flags=re.I)
    if not match:
        return text
    number = float(match.group(1))
    number_str = str(int(number)) if number == int(number) else str(number)
    return f"{prefix}{number_str}匹"


def normalize_energy_grade(value: Any) -> str:
    """Normalize explicit Chinese and numeric energy grades before comparison."""
    text = unicodedata.normalize("NFKC", _clean(value))
    if text in ("超一级", "超一级能效"):
        return "超一级"
    match = re.fullmatch(r"新?([一二三四五12345])级(?:能效)?", text)
    if match:
        level = match[1].translate(str.maketrans("一二三四五", "12345"))
        return "新一级" if level == "1" else level + "级"
    return SYNONYM_MAPS.get("energy_grade", {}).get(text, text)


def normalize_coil_rows(value: Any) -> str:
    """归并铜管排数写法：'2排'/'两排'->'双排'。"""
    text = _clean(value)
    if text in ("2排", "两排", "2排管"):
        return "双排"
    return text


def normalize_launch_date(value: Any) -> str:
    """归一并上市时间格式：'2024 ,3月'->'2024-03'、'2026-03'->'2026-03'、
    '2021'->'2021'、'2024年3月'->'2024-03'。粒度可不同（年/年月），
    同粒度内格式统一（YYYY 或 YYYY-MM）。无法识别返回原值。"""
    text = _clean(value)
    m = re.search(r"(\d{4})\s*[,，\-/年.]*\s*(\d{1,2})?\s*月?", text)
    if not m:
        return text
    year = m.group(1)
    month = m.group(2)
    if month:
        return f"{year}-{int(month):02d}"
    return year


def parse_apf(value: Any) -> float | None:
    # A range, an EER label or a sentence containing a number is not an APF reading.
    match = re.fullmatch(r"(?:APF\s*[:：=]?\s*)?([0-9]+(?:\.[0-9]+)?)", _clean(value), re.I)
    if not match:
        return None
    number = float(match[1])
    return number if math.isfinite(number) else None


def tier_apf_floor(ac_type: str, hp: Any = None) -> float:
    return 4.2 if ac_type == "立柜式" else 5.0


def tier_apf_preferred(ac_type: str, hp: Any = None) -> float:
    return 4.5 if ac_type == "立柜式" else 5.3


HARD_FIELDS = ("ac_type", "inverter", "apf")
HARDWARE = {"coil_rows": ("单排", "1.6排", "双排"), "throttle_type": ("电子膨胀阀", "毛细管")}
OFFICIAL = {"Gree": "gree.com.cn", "Leader": "leader.com.cn", "MideaMall": "midea.cn"}
FIELDS = (*HARD_FIELDS, "hp", "energy_grade", "air_flow", "cooling_capacity", "cooling_power",
          "heating_capacity", "heating_power", "indoor_noise", "outdoor_noise", "price",
          "refrigerant", "launch_date", "area", "control_mode", "indoor_size", "outdoor_size",
          "series", "cool_heat_type", "power_spec", "color", "swing_mode", "hp_class",
          "indoor_weight", "outdoor_weight", "currency")
SOURCE_ALIASES.update({s.lower(): s for s in (*OFFICIAL, "Suning")})
SOURCE_ORDER = ("PConline", "ZOL", "JD", *OFFICIAL, "Suning")


def canonical_source(value):
    return SOURCE_ALIASES.get(str(value).strip().lower(), "")


def safe_url(url):
    if not isinstance(url, str) or re.search(r"[\s\\<>\"'\x00-\x1f]", url):
        return False
    try:
        parsed = urlsplit(url)
        return (parsed.scheme in ("http", "https") and bool(parsed.hostname)
                and "." in parsed.hostname and not parsed.username and not parsed.password
                and not re.search(r"(?:^|\.)(?:local|localhost)\.?$|^[\d.]+$", parsed.hostname)
                and parsed.port in (None, 80, 443) and parsed.path not in ("", "/"))
    except ValueError:
        return False


def suning_sku_linked(row):
    """A Suning link must belong to this SKU even when imported from old state."""
    sku = str(row.get("source_product_id") or "")
    url = row.get("source_url")
    if row.get("source") != "Suning" or not re.fullmatch("[0-9]+", sku) or not safe_url(url):
        return False
    parts = urlsplit(url)
    return (parts.scheme == "https" and parts.netloc.lower() == "product.suning.com"
            and re.fullmatch(r"/[0-9]+/" + sku + r"\.html", parts.path) is not None)


def official_reading(source, url):
    domain = OFFICIAL.get(source)
    if not domain or not safe_url(url) or not url.startswith("https://"):
        return False
    host = urlsplit(url).hostname
    return host == domain or host.endswith("." + domain)


def check_publication(item: dict[str, Any]) -> tuple[bool, list[str]]:
    reasons = []
    kind = item.get("ac_type")
    if kind not in ("壁挂式", "立柜式"):
        reasons.append(f"ac_type={kind}（仅壁挂/立柜可发布）")
    if item.get("inverter") is not True:
        reasons.append("inverter 定频或未知")
    apf = parse_apf(item.get("apf"))
    if apf is None or apf < tier_apf_floor(kind):
        reasons.append(f"apf={apf} 未知或低于 {tier_apf_floor(kind)}")
    for key in (*HARD_FIELDS, "brand", "model"):
        if key in (item.get("conflicts") or {}):
            reasons.append(f"{key} 存在未核实差异")
    for field in HARDWARE:
        item.setdefault(field, "未知")
    return not reasons, reasons


def normalized_value(field, value):
    if field == "ac_type" and re.fullmatch(r"立柜式\((?:圆柱式设计|普通形状)\)",
                                            unicodedata.normalize("NFKC", str(value)).strip()):
        return "立柜式"
    if field == "apf":
        return parse_apf(value)
    if field == "inverter":
        return value if isinstance(value, bool) else None
    if field in ("indoor_weight", "outdoor_weight"):
        match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(kg|千克|公斤|g|克)?", str(value).strip(), re.I)
        if not match:
            return None
        weight = float(match[1]) / (1000 if (match[2] or "").lower() in ("g", "克") else 1)
        return weight if math.isfinite(weight) and weight > 0 else None
    if field in ("price", "cooling_capacity", "cooling_power", "heating_capacity", "heating_power", "air_flow"):
        units = {"price": r"(?:元|CNY)?", "air_flow": r"(?:m[³3]/h)?"}.get(field, "(?:k?W)?")
        match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(" + units + ")", str(value).strip(), re.I)
        if not match:
            return None
        number = float(match[1]) * (1000 if match[2].lower() == "kw" else 1)
        return number if math.isfinite(number) and number > 0 else None
    normalizer = {"hp": normalize_hp, "energy_grade": normalize_energy_grade,
                  "launch_date": normalize_launch_date}.get(field, _clean)
    return normalizer(value)


OFFICIAL_BRANDS = {"Gree": ("格力",), "Leader": ("统帅",), "MideaMall": ("美的", "华凌", "COLMO")}


def resolve_reading(field, facts, identity, brand, previous_conflicts=()):
    """Use the same arbitration at ingestion, incremental merge and publication."""
    readings = {}
    official = {}
    for fact in facts:
        value = normalized_value(field, fact.get("value"))
        if value in (None, "", "未知"):
            continue
        source = fact.get("source")
        readings.setdefault(value, fact)
        if (brand in OFFICIAL_BRANDS.get(source, ()) and official_reading(source, fact.get("url"))
                and normalize_model_identity(fact.get("model")) == identity):
            official.setdefault(value, fact)
    if len(official) == 1:
        return (*next(iter(official.items())), [])
    values = set(readings)
    for old in previous_conflicts:
        value = normalized_value(field, old)
        if value not in (None, "", "未知"):
            values.add(value)
    unresolved = sorted(values, key=str) if len(values) > 1 else []
    value, proof = next(iter(readings.items()), (None, {}))
    return value, proof, unresolved


def verified_hardware(field, fact, identity):
    return (isinstance(fact, dict) and fact.get("value") in HARDWARE[field]
            and safe_url(fact.get("url")) and bool(identity)
            and normalize_model_identity(fact.get("model")) == identity)


def reconcile_hardware(item, rows, cache=None):
    """An unresolved disagreement survives remerge. Do not vote by URL count."""
    identity = item["identity_key"]
    rows = list(rows)
    if cache:
        rows.append(cache)
    evidence, conflicts = {}, item.setdefault("conflicts", {})
    for field, options in HARDWARE.items():
        facts, values = [], set()
        for row in rows:
            values.update(v for v in row.get("conflicts", {}).get(field, []) if v in options)
            fact = row.get("hardware_evidence", {}).get(field)
            if "hardware_evidence" not in row or (not row["hardware_evidence"] and row.get("hardware_evidence_url")):
                # Historical single-link format. Never transfer truncated keys to other variants.
                url = row.get("hardware_evidence_url") or row.get("evidence_url")
                model = row.get("model")
                if (model and identity_of(row) == identity and
                        row.get("final") is not False and not row.get("model_mismatch")):
                    fact = {"model": model, "value": normalize_coil_rows(row.get(field)),
                            "url": url, "checked_at": row.get("checked_at")}
            if (row.get("identity_key") and not row.get("hardware_evidence") and
                    row.get("model") and identity_of(row) == identity and row.get(field) in options):
                # An unsupported contrary legacy claim warrants rechecking, never publication.
                values.add(row[field])
            if verified_hardware(field, fact, identity):
                values.add(fact["value"])
                facts.append(fact)
        item[field] = "未知"
        if len(values) > 1:
            conflicts[field] = sorted(values)
        elif facts and field not in conflicts:
            chosen = max(facts, key=lambda f: (str(f.get("checked_at") or ""), f["url"]))
            evidence[field] = {**chosen, "model": item["model"]}
            item[field] = chosen["value"]
        if facts:
            item.setdefault("field_evidence", {})[field] = [
                {**f, "source": "硬件核验", "raw": f.get("raw", f["value"])}
                for f in { (f["value"], f["url"]): f for f in facts }.values()
            ]
    item["hardware_evidence"] = evidence
    item.pop("hardware_evidence_url", None)
    urls = {f["url"] for f in evidence.values()}
    if len(urls) == 1:
        item["hardware_evidence_url"] = urls.pop()


def catalogue_brand(row):
    """Recognize an explicit sub-brand on a retail card, not the manufacturer's byline."""
    brand = normalize_brand(row.get("brand"))
    title = str(row.get("title") or "")
    if (brand == "海尔" and re.search("海尔(?:智家|出品)", title)
            and ("统帅" in title or re.search("leader", title, re.I))):
        return "统帅"
    return brand


def confirmed_catalogue_aliases(rows, baseline, identity):
    """A parent name alone never aliases another brand. Require two separately
    linked catalogue entries at the same provider and an independent exact
    child-brand detail with the same rated capacity and power in the baseline.
    """
    child = (baseline or {}).get("brand")
    parent = {"华凌": "美的", "统帅": "海尔"}.get(child)
    if not parent:
        return set()
    slug = {"华凌": "wahin", "统帅": "tongshuai"}[child]
    detail = baseline.get("detail_url", "")
    if (baseline.get("brand_slug") != slug or identity_of(baseline) != identity
            or not {"PConline", "ZOL"}.issubset(baseline.get("atomic_source_names", []))
            or not re.fullmatch(r"https://product\.pconline\.com\.cn/air_condition/" + slug +
                                r"/\d+_detail\.html", detail or "")):
        return set()
    urls = set(baseline.get("source_urls", []))
    if detail.replace("_detail.html", ".html") not in urls:
        return set()
    matched = {child: set(), parent: set()}
    for row in rows:
        name = catalogue_brand(row)
        url = row.get("source_url")
        if (name not in matched or row.get("source") != "ZOL" or identity_of(row) != identity
                or normalize_model_identity(row.get("title")) != identity or name not in row["title"]
                or url not in urls or not re.fullmatch(r"https://detail\.zol\.com\.cn/air-condition/index\d+\.shtml", url or "")):
            continue
        readings = row.get("zol_specs") or {}
        for label, key in (("制冷量", "cooling_capacity"), ("制冷功率", "cooling_power")):
            m = re.fullmatch(r"([0-9.]+)(?:\([0-9.]+-[0-9.]+\))?W", str(readings.get(label, "")).strip())
            if not m or not baseline.get(key) or normalized_value(key, m[1]) != baseline[key]:
                break
        else:
            matched[name].add(url)
    return matched[parent] if len(matched[child]) == len(matched[parent]) == 1 and matched[child].isdisjoint(matched[parent]) else set()


def merge_group(identity: str, rows: list[dict[str, Any]], baseline=None) -> dict[str, Any]:
    """Resolve comparable readings. Preserve provenance even when the winner is official."""
    def rank(row):
        url = row.get("detail_url") or row.get("source_url")
        return (not official_reading(canonical_source(row.get("source")), url),
                not bool(row.get("detail_url")), str(url), str(row.get("model")),
                json.dumps(row, ensure_ascii=False, sort_keys=True))

    rows = sorted(rows, key=rank)
    sources, urls, ranks, origins = set(), set(), [], []
    observations, conflicts = {}, {}
    aliases = confirmed_catalogue_aliases(rows, baseline, identity)
    brands, brand_evidence = [], []
    for row in rows:
        if row.get("brand") in (None, "", "未知"):
            continue
        name = catalogue_brand(row)
        if row.get("source") == "ZOL" and row.get("source_url") in aliases:
            name = baseline["brand"]
        brands.append(name)
        if row.get("brand") != name:
            brand_evidence.append({"source": row.get("source"), "raw": row["brand"],
                                   "value": name, "url": row.get("source_url")})
    brand = max(sorted(set(brands)), key=brands.count) if brands else ""
    if len(set(brands)) > 1:
        conflicts["brand"] = sorted(set(brands))
    model = next((precise_model(r) for r in rows if identity_of(r) == identity), "")
    merged = {"identity_key": identity, "model": model, "brand": brand,
              "title": brand + str(model).removeprefix(brand), "conflicts": conflicts,
              "field_evidence": observations, "brand_evidence": brand_evidence}
    for row in rows:
        if identity_of(row) != identity:
            conflicts.setdefault("model", []).append(str(row.get("model", "")))
        source = canonical_source(row.get("source"))
        if not source:
            continue
        sources.add(source)
        url = row.get("source_url") or row.get("detail_url")
        if safe_url(url):
            urls.add(url)
        origins.append({"source": source, "url": url if safe_url(url) else "",
                        "id": str(row.get("source_product_id") or row.get("sku_id") or ""),
                        "channel": str(row.get("source_category") or "")})
        if row.get("source_rank") is not None:
            ranks.append({"source": source, "rank": row["source_rank"]})
        detail = row.get("detail_url")
        proof_url = detail if safe_url(detail) else url
        fact_model = precise_model(row)
        for field in FIELDS:
            value = row.get(field)
            if value in (None, "", "未知"):
                continue
            value = normalized_value(field, value)
            if value is None:
                continue
            fact = {"source": source, "model": fact_model,
                    "raw": row.get(field + "_raw", row[field]),
                    "value": value, "url": proof_url if safe_url(proof_url) else "",
                    "checked_at": row.get("checked_at") or row.get("crawled_at")}
            bucket = observations.setdefault(field, [])
            if fact not in bucket:
                bucket.append(fact)
        for key in ("brand_slug", "detail_url"):
            if row.get(key):
                merged.setdefault(key, row[key])
    # Resolve *before* admission. Otherwise conflicting incoming reports can
    # exclude an exact match whose historical official specification resolves it.
    previous_conflicts = {}
    if baseline:
        old_brand = normalize_brand(baseline.get("brand"))
        if identity_of(baseline) != identity or (brand and old_brand and brand != old_brand):
            conflicts["model"] = ["历史型号或品牌不一致"]
        else:
            brand = brand or old_brand
            merged["brand"] = brand
            merged["title"] = brand + str(model).removeprefix(brand)
            previous_conflicts = baseline.get("conflicts", {})
            for field in FIELDS:
                for fact in baseline.get("field_evidence", {}).get(field, []):
                    if fact.get("model") and normalize_model_identity(fact["model"]) != identity:
                        raise ValueError(f"mismatched baseline {field} evidence for {identity}")
                    bucket = observations.setdefault(field, [])
                    if fact not in bucket:
                        bucket.append(fact)
    for field, facts in observations.items():
        chosen, proof, unresolved = resolve_reading(
            field, facts, identity, brand, previous_conflicts.get(field, []))
        if unresolved:
            conflicts[field] = unresolved
        if chosen is not None:
            merged[field] = chosen
            merged[field + "_raw"] = proof.get("raw", chosen)
    merged.update(atomic_source_names=sorted(sources, key=SOURCE_ORDER.index),
                  source_count=len(sources), source_urls=sorted(urls),
                  source_ranks=ranks, source_records=origins)
    reconcile_hardware(merged, rows)
    return merged


def load_source_artifact(path: Path, retired=None) -> list[dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"artifact load failed {path}: {exc}")
        return []
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
        return []
    if retired is not None and data.get("suning_quarantine"):
        if not all(row.get("source") == "Suning" for row in items):
            raise ValueError("quarantine data from another source")
        retired.extend(quarantine.entries(data["suning_quarantine"]))
    for item in items:
        item.setdefault("checked_at", item.get("scraped_at") or item.get("crawled_at"))
    return items


def gap_observations(items, source, plan, finished, verified):
    """A complete catalogue is a transport snapshot, not a batch of fresh readings."""
    if type(verified) is not int or verified < 0 or verified > 24:
        raise ValueError("invalid verified gap count")
    expected = {r["identity_key"] for r in plan["gaps"] if source in r["missing_sources"]}
    fresh = []
    for item in items:
        stamp = item.get("checked_at")
        if not isinstance(stamp, str) or not stamp.endswith("Z"):
            continue
        observed = int(datetime.fromisoformat(stamp[:-1] + "+00:00").timestamp())
        if observed > finished:
            raise ValueError("future observation")
        # No targeted run can exceed the AWS worker's 780 second lifetime.
        if finished - observed <= 780:
            if identity_of(item) not in expected:
                raise ValueError("fresh observation outside the requested source gaps")
            fresh.append(item)
    if len(fresh) != verified:
        raise ValueError("gap timestamps disagree with the source receipt")
    print(f"{source}: {len(fresh)} new gap observations from {len(items)} validated rows")
    return fresh


def main() -> int:
    parser = argparse.ArgumentParser(description="AC merge and gate")
    parser.add_argument("artifacts", nargs="+", help="source artifact json files")
    parser.add_argument("--baseline", type=Path, help="verified migrated baseline for exact-model gap updates")
    parser.add_argument("--output", required=True)
    parser.add_argument("--rejected-output", required=True)
    parser.add_argument("--min-source-records", type=int, default=50)
    parser.add_argument("--gap-finished", type=int)
    args = parser.parse_args()
    plan = None
    if args.gap_finished is not None:
        if not args.baseline:
            raise ValueError("gap processing needs a verified baseline")
        if __package__:
            from .analyze_single_source import analyze
        else:
            from analyze_single_source import analyze
        plan = analyze(json.loads(args.baseline.read_bytes()))

    retired = quarantine.local_entries()
    suning_inputs = []
    rows_by_source: dict[str, list[dict[str, Any]]] = {}
    for artifact_path in args.artifacts:
        items = load_source_artifact(Path(artifact_path), retired)
        minimum = max(args.min_source_records, 50)
        if len(items) < minimum:
            print(f"FAIL: incomplete artifact {artifact_path}: {len(items)} < {minimum}")
            return 1
        sources = {canonical_source(row.get("source")) for row in items}
        if len(sources) != 1 or "" in sources:
            print(f"FAIL: mixed or unknown sources in {artifact_path}")
            return 1
        source = sources.pop()
        if source == "Suning" and any(not suning_sku_linked(row) for row in items):
            print(f"FAIL: unverified Suning product link in {artifact_path}")
            return 1
        if source == "Suning":
            suning_inputs.append(items)
        print(f"{source} {artifact_path}: {len(items)} records")
        if plan is not None:
            doc = json.loads(Path(artifact_path).read_bytes())
            items = gap_observations(items, source, plan, args.gap_finished,
                                     doc["detail_results"]["gap_verified"])
        rows_by_source.setdefault(source, []).extend(items)

    prior = {}
    baseline = json.loads(args.baseline.read_bytes()) if args.baseline else {}
    retired = quarantine.entries(retired + quarantine.ledger(baseline))
    for batch in suning_inputs:
        usable = sum(not quarantine.revoked(identity_of(item), item["source_url"], retired,
                                            str(item["source_product_id"])) for item in batch)
        if usable < max(args.min_source_records, 50):
            print(f"FAIL: only {usable} usable Suning rows after quarantine")
            return 1
    if args.baseline:
        if not baseline.get("items"):
            raise ValueError("empty published baseline")
        for row in baseline["items"]:
            old = quarantine.clean(row, retired)
            key = identity_of(old)
            if not key or old.get("identity_key") != key or not check_publication(dict(old))[0] or key in prior:
                raise ValueError("invalid or ambiguous baseline, migrate before merging")
            prior[key] = old
    rejected = []
    blocked = set()
    # 身份分组（型号归一）
    groups: dict[str, list[dict[str, Any]]] = {}
    unidentified: list[dict[str, Any]] = []
    for source, items in rows_by_source.items():
        for item in items:
            identity = identity_of(item)
            raw_identity = normalize_model_identity(item.get("model_raw"))
            if raw_identity and raw_identity != identity:
                affected = {identity, raw_identity} & prior.keys()
                blocked.update(affected)
                rejected.append({"identity_key": identity, "conflicts": {"model": [identity, raw_identity]},
                                 "source_urls": [item.get("source_url")], "reject_reasons": ["model mismatch"]})
                continue
            if source == "Suning" and quarantine.revoked(
                    identity, item.get("source_url"), retired, str(item.get("source_product_id", ""))):
                continue
            if not identity:
                unidentified.append(item)
                continue
            item.setdefault("source", source)
            groups.setdefault(identity, []).append(item)
    print(f"identities: {len(groups)}, unidentified: {len(unidentified)}")

    merged_items = [merge_group(key, rows, prior.get(key)) for key, rows in groups.items()]
    merged_items.sort(key=lambda m: (-m["source_count"], m["identity_key"]))
    accepted: list[dict[str, Any]] = []
    for item in merged_items:
        ok, reasons = check_publication(item)
        for field in HARD_FIELDS:
            if not any(safe_url(f.get("url")) and normalized_value(field, f.get("value")) == item.get(field)
                       for f in item["field_evidence"].get(field, [])):
                reasons.append(f"{field} 缺少对应来源")
        if ok and not reasons:
            accepted.append(item)
        else:
            item["reject_reasons"] = reasons
            rejected.append(item)
            if item["identity_key"] in prior:
                blocked.add(item["identity_key"])
    print(f"accepted={len(accepted)} rejected={len(rejected)}")
    rej = Path(args.rejected_output)
    rej.parent.mkdir(parents=True, exist_ok=True)
    rej.write_text(json.dumps({"count": len(rejected), "items": rejected, "blocked": sorted(blocked)},
                              ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    retirement_only = (plan is not None and not any(rows_by_source.values())
                       and any(r not in quarantine.ledger(baseline) for r in retired))
    if retirement_only:
        # A revoked Suning link can be the only change. Reuse only already
        # admitted rows, cleaned and rechecked above, never stale catalogue data.
        accepted = list(prior.values())
    if blocked or not accepted:
        print(f"FAIL: {len(blocked)} published model conflicts, {len(accepted)} accepted")
        return 1

    payload = {
        "schema_version": "2.0",
        "generated_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "count": len(accepted),
        "sources": list(rows_by_source.keys()),
        "pipeline": {
            "accepted": len(accepted),
            "rejected": len(rejected),
            "identities": len(groups),
            "unidentified": len(unidentified),
            "suning_quarantine": retired,
        },
        "items": accepted,
    }
    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=1) + "\n",
                   encoding="utf-8")
    print(f"candidate written: {out} ({len(accepted)} accepted)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

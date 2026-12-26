#!/usr/bin/env python3
"""Validate release data and stage it with filter config for Pages."""

from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
import re
from pathlib import Path

try:
    from scripts.audit_pages_payload import audit_payload
except ModuleNotFoundError:
    from audit_pages_payload import audit_payload


FILES = {"latestJson": "data/latest.json", "filterConditions": "data/filter_conditions.json"}
ASSETS = {"index.html", "app.js", "styles.css", *FILES.values()}
CONTROLS = {"CNAME", "_headers"}  # Hosting configuration, not served by every CDN.
MANIFEST = "data/manifest.json"


def descriptor(data):
    return {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}


# Exact catalogue names only. JD, Suning and ZOL can report just 三菱.
# Keep it distinct from the two more specific names. Never infer a brand
# from a model-contaminated string at this stage.
BRANDS = set("格力 美的 海尔 奥克斯 TCL 海信 科龙 长虹 华凌 小米 米家 统帅 COLMO 卡萨帝 小天鹅 "
             "三菱 三菱电机 三菱重工 大金 松下 志高 创维 康佳 格兰仕 月兔 申花 云米 追觅 海信空调 TCL空调 "
             # Additional AC brands observed with model codes in crawl_state/zol/enriched.jsonl.
             "日立 富士通 富士通将军 万宝 扬子 澳柯玛 三星 美博 荣事达 CHEBLO 春兰 新飞 新科 东宝 "
             "JHS 夏新 乐京 华蒜 先科 帝智 威力".split())


def check_quality(items, checks):
    brands = [str(i.get("brand") or "").strip() for i in items]
    domains = {
        "hp": r"[大小]?\d+(?:\.\d+)?匹",
        "energy_grade": r"超一级|新一级|[1-5]级",
        "coil_rows": r"未知|(?:\d+(?:\.\d+)?|双|单)排",
        "throttle_type": r"电子膨胀阀|毛细管|未知",
    }
    quality = checks["quality"] = {
        "total": len(items),
        "with_model": sum("KFR" in (i.get("model") or i.get("title") or "") for i in items),
        "with_apf": sum(bool(i.get("apf")) for i in items),
        "with_hp": sum(bool(i.get("hp")) for i in items),
        "with_energy": sum(bool(i.get("energy_grade")) for i in items),
        "multi_source": sum(len(i["atomic_source_names"]) >= 2 for i in items),
        "brand_polluted": sum(bool(re.search(r"KFR|KFD?\s*[-－]?\s*\d", name, re.I)) for name in brands),
        "unknown_brands": sorted(set(brands) - BRANDS)[:10],
    }
    for key, pattern in domains.items():
        quality["bad_" + key] = sorted({str(i[key]) for i in items
                                        if i.get(key) not in (None, "") and not re.fullmatch(pattern, str(i[key]))})[:10]
    if (quality["with_apf"] != len(items) or quality["brand_polluted"] or quality["unknown_brands"]
            or any(quality["bad_" + key] for key in domains)):
        raise ValueError("invalid published values, see quality checks")


def require_valid(payload):
    errors = audit_payload(payload)
    if errors:
        raise ValueError("invalid release payload: " + "; ".join(errors[:10]))
    if type(payload.get("count")) is not int or not payload["items"] or payload["count"] != len(payload["items"]):
        raise ValueError("empty data or inconsistent release row count")
    check_quality(payload["items"], {})


def build_manifest(site, *, baseline_only=False):
    site = Path(site)
    assets, controls = {}, {}
    for path in site.rglob("*"):
        name = path.relative_to(site).as_posix()
        if path.is_symlink() or (not path.is_dir() and name not in ASSETS | CONTROLS | {MANIFEST}):
            raise ValueError(f"unexpected site asset: {name}")
        if path.is_dir() or name == MANIFEST:
            continue
        if not path.is_file() or not 0 < path.stat().st_size <= 64 * 1024 * 1024:
            raise ValueError(f"invalid asset size: {name}")
        (controls if name in CONTROLS else assets)[name] = descriptor(path.read_bytes())
    if assets.keys() != ASSETS:
        raise ValueError(f"missing site assets: {sorted(ASSETS - assets.keys())}")
    payload = json.loads((site / FILES["latestJson"]).read_bytes())
    if not baseline_only:
        require_valid(payload)
    elif not payload.get("items") or payload.get("count") != len(payload["items"]):
        raise ValueError("inconsistent baseline row count")
    if not isinstance(json.loads((site / FILES["filterConditions"]).read_bytes()), dict):
        raise ValueError("invalid filter configuration")
    counts = Counter(source for item in payload["items"] for source in set(item["atomic_source_names"]))
    return {
        "schemaVersion": payload.get("schema_version", 1),
        "updatedAt": payload["generated_at"],
        "rowCount": len(payload["items"]),
        "sourceCounts": dict(sorted(counts.items())),
        "files": FILES,
        "assets": assets,
        "controls": controls,
    }


def validate_site(site, *, baseline_only=False):
    manifest = json.loads((Path(site) / MANIFEST).read_bytes())
    if not manifest.get("assets"):
        raise ValueError("legacy archive is baseline-only; run remerge-and-publish before deployment")
    if manifest != build_manifest(site, baseline_only=baseline_only):
        raise ValueError("staged assets or row counts differ from the release manifest")
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", required=True)
    parser.add_argument("--config", default="config/filter_conditions.json")
    parser.add_argument("--docs-dir", default="docs")
    args = parser.parse_args()
    payload = json.loads(Path(args.input).read_text(encoding="utf-8"))
    require_valid(payload)
    docs_data = Path(args.docs_dir) / "data"
    docs_data.mkdir(parents=True, exist_ok=True)
    (docs_data / "latest.json").write_text(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )
    config = json.loads(Path(args.config).read_text(encoding="utf-8"))
    (docs_data / "filter_conditions.json").write_text(
        json.dumps(config, ensure_ascii=False, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )
    manifest = build_manifest(args.docs_dir)
    (docs_data / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )
    print(f"prepared {payload['count']} records in {docs_data}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

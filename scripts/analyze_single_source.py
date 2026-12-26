#!/usr/bin/env python3
"""Measure product-link gaps and rank exact AC identities for source-local discovery."""

from __future__ import annotations

import argparse
import json
import re
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit

try:
    from scripts.merge_data import (check_publication, identity_of, parse_apf, safe_url,
                                    tier_apf_preferred, verified_hardware)
except ModuleNotFoundError:
    from merge_data import (check_publication, identity_of, parse_apf, safe_url,
                            tier_apf_preferred, verified_hardware)


# Only catalogue links identify a product. A search page, a source label or a
# hardware article is not a second supplier. Never feed these URLs to a crawler.
DETAIL_PATHS = {
    "item.jd.com": ("JD", r"/[1-9]\d*\.html"),
    "product.pconline.com.cn": ("PConline", r"/air_condition/[\w-]+/\d+(?:_detail)?\.html"),
    "detail.zol.com.cn": ("ZOL", r"/(?:air-condition/index\d+\.shtml|\d+/\d+/param\.shtml)"),
    "product.suning.com": ("Suning", r"/\d+/\d+\.html"),
    "www.midea.cn": ("MideaMall", r"/detail/index[-_/]\d+(?:\.html)?"),
    "www.gree.com.cn": ("Gree", r"/cmsProduct/view/\d+"),
    "www.leader.com.cn": ("Leader", r"/air-conditioners/[^?#]+\.shtml"),
}
TARGETS = ("PConline", "ZOL", "JD", "Suning")


def link_source(url):
    if not safe_url(url):
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    rule = DETAIL_PATHS.get(parts.netloc.lower())
    if rule and parts.scheme == "https" and re.fullmatch(rule[1], parts.path):
        return rule[0]
    return None


def model_key(row):
    return identity_of(row)


def _measure(payload):
    rows = payload.get("items")
    if not isinstance(rows, list) or not rows or payload.get("count", len(rows)) != len(rows):
        raise ValueError("missing, empty or inconsistent published payload")
    index, ambiguous, excluded = {}, set(), 0
    owners = {}
    for row in rows:
        key = model_key(row)
        if not key or key != row.get("identity_key") or not check_publication(dict(row))[0]:
            excluded += 1
            continue
        preferred = parse_apf(row["apf"]) >= tier_apf_preferred(row["ac_type"])
        if key in index:
            ambiguous.add(key)
            continue
        links = set()
        for url in row.get("source_urls") or []:
            source = link_source(url)
            if not source or source not in (row.get("atomic_source_names") or []):
                continue
            path = urlsplit(url).path
            anchor = (source, path)
            links.add(anchor)
            owners.setdefault(anchor, set()).add(key)
        missing = [f for f in ("throttle_type", "coil_rows")
                   if not verified_hardware(f, (row.get("hardware_evidence") or {}).get(f), key)]
        index[key] = dict(identity_key=key, preferred=preferred,
                          links=links, missing_hardware=missing,
                          conflicts=sorted(row.get("conflicts") or {}))
    for key in ambiguous:
        del index[key]
    for item in index.values():
        links = item.pop("links")
        item["anchors"] = sorted((s, path) for s, path in links if len(owners[s, path]) == 1)
        item["linked_sources"] = sorted({s for s, path in item["anchors"]})
        item["missing_sources"] = sorted(set(TARGETS) - set(item["linked_sources"]))
    return index, ambiguous, excluded


def analyze(payload, previous=None):
    current, ambiguous, excluded = _measure(payload)
    gaps = [row for row in current.values() if row["missing_sources"]]
    gaps.sort(key=lambda r: (len(r["linked_sources"]) >= 2, not r["preferred"],
                             not bool(r["missing_hardware"] or r["conflicts"]), r["identity_key"]))
    changes = Counter()
    recovered = []
    if previous:
        prior, old_ambiguous, _ = _measure(previous)
        changes["ambiguous"] = len(old_ambiguous)
        for key, old in prior.items():
            before = set(old["linked_sources"])
            if len(before) >= 2:
                continue
            if key in ambiguous:
                changes["ambiguous"] += 1
            elif key not in current:
                changes["missing"] += 1
            elif not set(old["anchors"]).intersection(current[key]["anchors"]):
                changes["unconfirmed"] += 1
            elif len(current[key]["linked_sources"]) < 2:
                changes["still_single"] += 1
            else:
                changes["recovered"] += 1
                recovered.append({"identity_key": key, "added": sorted(set(current[key]["linked_sources"]) - before)})
    for item in current.values():
        item.pop("anchors")
    return {
        "schema": 1, "eligible": len(current), "ambiguous": len(ambiguous), "excluded": excluded,
        "link_counts": dict(Counter(str(len(row["linked_sources"])) for row in current.values())),
        "by_source": {s: sum(s in r["missing_sources"] for r in gaps) for s in TARGETS},
        "previous": dict(changes), "recovered": recovered, "gaps": gaps,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--payload", required=True, type=Path)
    parser.add_argument("--previous", type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    report = analyze(json.loads(args.payload.read_text(encoding="utf-8")),
                     json.loads(args.previous.read_text(encoding="utf-8")) if args.previous else None)
    if not report["eligible"]:
        raise ValueError("no eligible unambiguous models to analyze")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(json.dumps({k: v for k, v in report.items() if k not in ("gaps", "recovered")}))


if __name__ == "__main__":
    main()

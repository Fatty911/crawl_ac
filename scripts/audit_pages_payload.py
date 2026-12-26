#!/usr/bin/env python3
"""Audit the AC Pages payload: structure, publication eligibility, identity
duplicates, and source regression against the published baseline."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

if __package__:
    from . import merge_data as ac
    from .verify_publish_superset import regressions
else:
    import merge_data as ac
    from verify_publish_superset import regressions


REQUIRED_ITEM_FIELDS = (
    "identity_key",
    "title",
    "brand",
    "model",
    "ac_type",
    "inverter",
    "apf",
    "atomic_source_names",
    "source_count",
    "source_urls",
    "source_ranks",
)


def audit_payload(payload: dict, baseline: dict | None = None) -> list[str]:
    items = payload.get("items")
    if not isinstance(items, list) or not items:
        return ["items missing or empty"]
    errors = []
    if payload.get("count", len(items)) != len(items):
        errors.append("count mismatch")
    retired = ac.quarantine.ledger(payload)
    seen, sources = set(), set()
    for index, item in enumerate(items):
        label = f"item[{index}]"
        if not isinstance(item, dict):
            errors.append(f"{label}: invalid record")
            continue
        try:
            if ac.quarantine.clean(item, retired) != item:
                errors.append(f"{label}: retired Suning link or evidence")
        except ValueError as exc:
            errors.append(f"{label}: {exc}")
        for field in (*REQUIRED_ITEM_FIELDS, *ac.HARDWARE):
            if field not in item:
                errors.append(f"{label}: missing {field}")
        key = ac.identity_of(item)
        if not key or key != item.get("identity_key"):
            errors.append(f"{label}: unverified identity {key}")
        if key in seen:
            errors.append(f"{label}: duplicate identity {key}")
        seen.add(key)
        valid, reasons = ac.check_publication(dict(item))
        if not valid:
            errors.extend(f"{label}: {r}" for r in reasons)
        names = item.get("atomic_source_names") or []
        if (not isinstance(names, list) or not names or
                any(not name or name != ac.canonical_source(name) for name in names)
                or len(names) != len(set(names)) or item.get("source_count") != len(names)):
            errors.append(f"{label}: invalid independent source_count or names")
        else:
            sources.update(names)
        if not item.get("source_urls") or not all(ac.safe_url(u) for u in item["source_urls"]):
            errors.append(f"{label}: invalid source_urls")
        for field in ac.HARD_FIELDS:
            value = ac.normalized_value(field, item.get(field))
            facts = item.get("field_evidence", {}).get(field, [])
            resolved, _, disputed = ac.resolve_reading(field, facts, key, item.get("brand"))
            if disputed or resolved != value:
                errors.append(f"{label}: {field} disagrees with evidence or is unresolved")
            if any(f.get("model") and ac.normalize_model_identity(f["model"]) != key for f in facts):
                errors.append(f"{label}: mismatched {field} evidence model")
            if not any(ac.safe_url(f.get("url")) and ac.normalized_value(field, f.get("value")) == value
                       and (field != "inverter" or f.get("value") is True) for f in facts):
                errors.append(f"{label}: missing positive {field} evidence")
        for field in ac.HARDWARE:
            value = item.get(field)
            proof = item.get("hardware_evidence", {}).get(field)
            if value == "未知" and proof is None:
                continue
            if (not ac.verified_hardware(field, proof, key) or proof["value"] != value
                    or field in item.get("conflicts", {})):
                errors.append(f"{label}: missing or conflicting evidence for {field}")
    if "sources" in payload and sources != set(payload["sources"]):
        errors.append("payload source inventory mismatch")
    if baseline is not None:
        if not baseline.get("items"):
            errors.append("missing published baseline")
        else:
            errors.extend(regressions(baseline, payload))
    return errors


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--payload", required=True)
    parser.add_argument("--baseline", default=None)
    args = parser.parse_args()

    payload = json.loads(Path(args.payload).read_text(encoding="utf-8"))
    baseline = None
    if args.baseline:
        baseline = json.loads(Path(args.baseline).read_text(encoding="utf-8"))

    errors = audit_payload(payload, baseline)
    if errors:
        print(f"AUDIT FAIL: {len(errors)} errors")
        for error in errors[:40]:
            print(" -", error)
        return 1
    print(f"AUDIT PASS: {len(payload.get('items', []))} items, "
          f"sources={payload.get('sources')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

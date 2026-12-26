#!/usr/bin/env python3
"""Fail if a proposed payload drops an eligible published identity."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

if __package__:
    from .merge_data import identity_of, canonical_source, quarantine
    from .preserve_publish_baseline import baseline_rows
else:
    from merge_data import identity_of, canonical_source, quarantine
    from preserve_publish_baseline import baseline_rows


def identities(payload, eligible_only=False):
    rows = baseline_rows(payload) if eligible_only else payload["items"]
    return {identity_of(row) for row in rows}


def regressions(baseline, candidate):
    current = {identity_of(row): row for row in candidate["items"]}
    errors = []
    retired = quarantine.ledger(candidate)
    if any(r not in retired for r in quarantine.ledger(baseline)):
        errors.append("source regression: dropped quarantine receipts")
    for previous in baseline_rows(baseline):
        previous = quarantine.clean(previous, retired)
        key = identity_of(previous)
        item = current.get(key)
        if not item:
            errors.append(f"identity regression: missing {key}")
            continue
        if quarantine.clean(item, retired) != item:
            errors.append(f"retired Suning link restored: {key}")
        sources = {canonical_source(s) for s in previous.get("atomic_source_names", [])}
        lost = sources - set(item.get("atomic_source_names", []))
        lost_urls = set(previous.get("source_urls", [])) - set(item.get("source_urls", []))
        if lost or lost_urls:
            errors.append(f"source regression: {key} lost {sorted(lost)} and {len(lost_urls)} links")
    return errors


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--baseline", required=True)
    parser.add_argument("--candidate", required=True)
    args = parser.parse_args()
    baseline_path = Path(args.baseline)
    if not baseline_path.exists() or baseline_path.stat().st_size == 0:
        print("missing required published baseline")
        return 2
    baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
    candidate = json.loads(Path(args.candidate).read_text(encoding="utf-8"))
    if not baseline.get("items") or not candidate.get("items"):
        print("missing baseline or candidate records")
        return 2
    missing = regressions(baseline, candidate)
    if missing:
        print(f"publish shrink detected: {len(missing)} regressions: {missing[:5]}", file=sys.stderr)
        for key in sorted(missing)[:20]:
            print(f"  {key}", file=sys.stderr)
        return 2
    print(f"superset verified: {len(identities(baseline, eligible_only=True))} baseline identities retained")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

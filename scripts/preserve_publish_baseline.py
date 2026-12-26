"""Migrate legacy identities, merge partial updates and preserve per-model provenance."""
from __future__ import annotations

import argparse
import json
import re
from collections import defaultdict
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

if __package__:
    from . import merge_data as ac
else:
    import merge_data as ac


@lru_cache(maxsize=1)
def legacy_observations():
    # Use only URLs already present in a verified legacy publication. Do not
    # infer a variant's APF or hardware from a similarly named sibling.
    lookup = {}
    for name in ("pconline/enriched", "zol/enriched", "jd/enriched", "suning/items"):
        path = Path(__file__).resolve().parents[1] / "crawl_state" / (name + ".jsonl")
        if not path.exists():
            continue
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                observation = json.loads(line)
                if name == "suning/items" and not ac.suning_sku_linked(observation):
                    continue
                url = observation.get("source_url")
                if url and ac.identity_of(observation):
                    observation["model"] = ac.precise_model(observation)
                    if url in lookup and ac.identity_of(lookup[url]) != ac.identity_of(observation):
                        raise ValueError("ambiguous ownership of archived source URL")
                    lookup[url] = observation
    return lookup


def baseline_rows(payload, migrations=None):
    for row in payload.get("items", []):
        if not ac.check_publication(dict(row))[0]:
            continue
        key = ac.identity_of(row)
        if not key:
            raise ValueError("cannot identify eligible baseline row: " + str(row.get("identity_key")))
        old = row.get("identity_key")
        legacy = not row.get("field_evidence")
        if legacy and row.get("brand") == "海尔" and row.get("brand_slug") == "tongshuai":
            url = str(row.get("detail_url") or "").replace("_detail.html", ".html")
            source = legacy_observations().get(url, {})
            if (url in row.get("source_urls", []) and source.get("source") == "PConline"
                    and source.get("brand") == "统帅" and ac.identity_of(source) == key
                    and re.fullmatch(r"https://product\.pconline\.com\.cn/air_condition/tongshuai/\d+\.html", url)):
                row = dict(row, brand="统帅", brand_evidence=[{
                    "source": "PConline", "url": url, "raw": "海尔", "value": "统帅"}])
        if legacy and len(row.get("source_urls", [])) > 1:
            lookup = legacy_observations()
            linked = [lookup[u] for u in row["source_urls"] if u in lookup]
            variants = defaultdict(list)
            for obs in linked:
                variants[ac.identity_of(obs)].append(obs)
            suspect = (any(mark in key for mark in ("@", "+")) and old != key
                       or not ac.normalize_model_identity(row.get("model"))
                       or (row.get("model_raw") and ac.normalize_model_identity(row["model_raw"]) != key))
            if len(variants) > 1 or suspect:
                missing = sorted(set(row["source_urls"]) - lookup.keys())
                if key not in variants:
                    raise ValueError(f"incomplete legacy split for {old}")
                if missing:
                    # Suning merchant URLs can change independently of a model.
                    # Quarantine unresolved listing URLs outside the published product.
                    # Only an independently qualifying, exact primary detail may survive.
                    anchored = any(obs.get("source") == "PConline" and obs.get("detail_url")
                                   and obs["detail_url"] == row.get("detail_url")
                                   and ac.check_publication(dict(obs))[0]
                                   and all(ac.normalized_value(f, obs.get(f)) == ac.normalized_value(f, row.get(f))
                                           for f in ac.HARD_FIELDS) for obs in variants[key])
                    if not anchored or not all(re.fullmatch(r"https://product\.suning\.com/\d+/\d+\.html", u)
                                               for u in missing):
                        raise ValueError(f"incomplete legacy split for {old}")
                recovered = []
                for variant, records in variants.items():
                    part = ac.merge_group(variant, records)
                    if ac.check_publication(part)[0]:
                        recovered.append(part)
                if not recovered:
                    raise ValueError(f"no verified child for {old}")
                if migrations is not None:
                    migrations.append({"from": old, "eligible": [i["identity_key"] for i in recovered],
                                       "unassigned_urls": missing,
                                       "unverified": sorted(set(variants) - {i["identity_key"] for i in recovered})})
                yield from recovered
                continue
        if old != key and migrations is not None:
            migrations.append({"from": old, "eligible": [key]})
        yield row


def _facts(row, field, generated):
    existing = row.get("field_evidence", {}).get(field)
    if existing:
        return [{"model": ac.precise_model(row), **fact} for fact in existing]
    value = row.get(field)
    if value in (None, "", "未知"):
        return []
    # An old aggregate is not evidence that each provider reported this value.
    url = row.get("detail_url") or next(iter(row.get("source_urls") or []), "")
    return [{"source": "历史发布", "model": ac.precise_model(row), "url": url if ac.safe_url(url) else "",
             "value": value, "raw": row.get(field + "_raw", value),
             "checked_at": generated}]


def _unique(entries):
    seen = set()
    for entry in entries:
        # Repeated polling of an unchanged reading should not grow the site indefinitely.
        content = {k: v for k, v in entry.items() if k != "checked_at"} if isinstance(entry, dict) else entry
        signature = json.dumps(content, sort_keys=True, ensure_ascii=False)
        if signature not in seen:
            seen.add(signature)
            yield entry


def combine(key, fresh, historical, cache, generated):
    rows = fresh + historical
    first = rows[0]
    model = ac.precise_model(first)
    if not model:
        raise ValueError(f"no precise model for {key}")
    brand = ac.normalize_brand(first.get("brand"))
    if len({ac.normalize_brand(i["brand"]) for i in rows if i.get("brand") not in (None, "", "未知")}) > 1:
        raise ValueError(f"ambiguous brand for {key}")
    sources = {ac.canonical_source(s) for r in rows for s in r.get("atomic_source_names", [])}
    if "" in sources or not sources:
        raise ValueError(f"unrecognized source for {key}")
    item = {**first, "identity_key": key, "model": model, "brand": brand,
            "title": brand + model.removeprefix(brand), "source_count": len(sources),
            "atomic_source_names": sorted(sources, key=ac.SOURCE_ORDER.index),
            "conflicts": dict(first.get("conflicts", {})), "field_evidence": {}}
    for name in ("source_urls", "source_ranks", "source_records", "brand_evidence"):
        item[name] = list(_unique(v for r in rows for v in r.get(name, [])))
    for field in ac.FIELDS:
        facts = list(_unique(f for r in rows for f in _facts(r, field, generated)))
        if not facts:
            continue
        item["field_evidence"][field] = facts
        prior = [value for row in rows for value in row.get("conflicts", {}).get(field, [])]
        value, proof, unresolved = ac.resolve_reading(field, facts, key, brand, prior)
        if unresolved:
            item["conflicts"][field] = unresolved
        else:
            item["conflicts"].pop(field, None)
        if value is not None:
            item[field] = value
            item[field + "_raw"] = proof.get("raw", value)
    for field in ("brand_slug", "detail_url"):
        for row in rows:
            if row.get(field) not in (None, "", "未知"):
                item[field] = row[field]
                break
    ac.reconcile_hardware(item, rows, cache.get(key))
    for field in ac.HARDWARE:
        previous = [f for row in rows for f in row.get("field_evidence", {}).get(field, [])
                    if ac.verified_hardware(field, f, key)]
        facts = item["field_evidence"].get(field, [])
        if previous or facts:
            bound = ({**f, "model": model} for f in facts + previous)
            item["field_evidence"][field] = sorted(_unique(bound), key=lambda f: (f["url"], f["value"]))
    valid, reasons = ac.check_publication(item)
    if not valid:
        raise ValueError(f"unresolved baseline conflict {key}: {reasons}")
    return item


def preserve(candidate, baseline, cache=None):
    migrations = list((baseline or {}).get("pipeline", {}).get("migrations", []))
    retired = ac.quarantine.entries(ac.quarantine.ledger(candidate, baseline) + ac.quarantine.local_entries())
    fresh, history = defaultdict(list), defaultdict(list)
    for row in candidate["items"]:
        row = ac.quarantine.clean(row, retired)
        key = ac.identity_of(row)
        if not key or not ac.check_publication(dict(row))[0]:
            raise ValueError("ineligible candidate " + str(row.get("model")))
        fresh[key].append(row)
    old = baseline or {}
    for row in baseline_rows(old, migrations):
        history[ac.identity_of(row)].append(ac.quarantine.clean(row, retired))
    items = []
    for key in dict.fromkeys([*fresh, *history]):
        item = combine(key, fresh.get(key, []), history.get(key, []), cache or {}, old.get("generated_at"))
        items.append(ac.quarantine.clean(item, retired))
    return {
        "schema_version": "2.0",
        "generated_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "count": len(items),
        "sources": sorted({s for i in items for s in i["atomic_source_names"]}, key=ac.SOURCE_ORDER.index),
        "pipeline": {**candidate.get("pipeline", {}), "candidate_count": len(fresh),
                     "baseline_count": len(history), "preserved_count": len(history.keys() - fresh.keys()),
                     "migrations": migrations, "suning_quarantine": retired},
        "items": items,
    }


def read_payload(path):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data.get("items"), list) or not data["items"] or data.get("count", len(data["items"])) != len(data["items"]):
        raise ValueError("invalid or empty payload " + str(path))
    return data


def main():
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--candidate")
    mode.add_argument("--rebuild", action="store_true", help="migrate the verified baseline without crawling")
    parser.add_argument("--baseline", required=True)
    parser.add_argument("--cache")
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    cache = json.loads(Path(args.cache).read_text(encoding="utf-8")) if args.cache and Path(args.cache).exists() else {}
    result = preserve(read_payload(args.candidate) if args.candidate else {"items": []}, read_payload(args.baseline), cache)
    if not result["items"]:
        raise ValueError("no eligible records")
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(
        f"baseline={result['pipeline']['baseline_count']} "
        f"candidate={result['pipeline']['candidate_count']} "
        f"preserved={result['pipeline']['preserved_count']} "
        f"published={result['count']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

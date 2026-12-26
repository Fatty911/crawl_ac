"""Retire only invalid Suning links. Never exempt the associated model from retention."""
from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import urlsplit

STATE = Path("crawl_state/suning/quarantined.jsonl")


def product(url):
    if not isinstance(url, str):
        return ""
    try:
        parts = urlsplit(url)
    except ValueError:
        return ""
    if parts.scheme != "https" or parts.netloc.lower() != "product.suning.com":
        return ""
    match = re.fullmatch(r"/[0-9]+/([0-9]+)\.html", parts.path)
    return match[1] if match else ""


def entries(rows):
    if __package__:
        from .merge_data import identity_of
    else:
        from merge_data import identity_of
    result = {}
    for row in rows:
        if row.get("source") != "Suning":
            raise ValueError("invalid Suning quarantine source")
        sku = str(row.get("source_product_id") or "")
        if not re.fullmatch(r"[0-9]+", sku):
            continue
        key = identity_of(row)
        url = row.get("source_url")
        record = {"source": "Suning", "source_product_id": sku}
        if key:
            record["model"] = key
        if product(url):
            record["source_url"] = url.split("?")[0].split("#")[0]
        result[json.dumps(record, sort_keys=True)] = record
    return [result[k] for k in sorted(result)]


def local_entries():
    if not STATE.is_file():
        return []
    with STATE.open(encoding="utf8") as stream:
        return entries(json.loads(line) for line in stream if line.strip())


def ledger(*payloads):
    return entries(r for payload in payloads if payload
                   for r in payload.get("pipeline", {}).get("suning_quarantine", []))


def revoked(key, url, records, sku=None):
    # A misbound URL can belong to another legitimate product. Only revoke that
    # URL on its former owner. SKU numbers never identify another provider.
    code = product(url)
    return any((sku and sku == r["source_product_id"]) or
               (code and code == r["source_product_id"]) or
               (code and key and key == r.get("model") and
                product(r.get("source_url")) == code) for r in records)


def clean(row, records):
    """Remove retired source associations and dependent facts before arbitration."""
    if not records:
        return row
    if __package__:
        from . import merge_data as ac
    else:
        import merge_data as ac
    key = ac.identity_of(row)
    urls = row.get("source_urls", [])
    origins = row.get("source_records", [])
    removed = {u for u in urls if revoked(key, u, records)}
    bad_records = [r for r in origins if r.get("source") == "Suning"
                   and revoked(key, r.get("url"), records, str(r.get("id", "")))]
    bad_origins = {r["url"] for r in bad_records if r.get("url")}
    shared = {r.get("url") for r in origins if r.get("source") != "Suning"}
    removed.update(bad_origins - shared)

    def bad(url):
        return bool(url and (url in removed or revoked(key, url, records)))

    def bad_fact(fact):
        url = fact.get("url")
        return bad(url) or (fact.get("source") == "Suning" and url in bad_origins)

    fields = row.get("field_evidence", {})
    if not (removed or bad_records or bad(row.get("detail_url")) or bad(row.get("hardware_evidence_url"))
            or any(bad_fact(f) for values in fields.values() for f in values)
            or any(bad_fact(f) for f in row.get("brand_evidence", []))
            or any(bad_fact(f) for f in row.get("hardware_evidence", {}).values())):
        return row
    # A legacy aggregate without per-field evidence must keep its original
    # detail anchor. Never re-attribute an old APF to the next surviving URL.
    anchor = row.get("detail_url") or next(iter(urls), "")
    if bad(anchor) and any(not fields.get(k) for k in ac.HARD_FIELDS):
        raise ValueError(f"quarantine invalidates the admission evidence for {key}")
    out = dict(row)
    out["source_urls"] = [u for u in urls if not bad(u)]
    out["brand_evidence"] = [f for f in row.get("brand_evidence", []) if not bad_fact(f)]
    out["source_records"] = [r for r in origins if r not in bad_records and not bad(r.get("url"))]
    if not any(product(u) for u in out["source_urls"]):
        out["atomic_source_names"] = [n for n in row.get("atomic_source_names", []) if n != "Suning"]
        out["source_count"] = len(out["atomic_source_names"])
        out["source_ranks"] = [r for r in row.get("source_ranks", []) if r.get("source") != "Suning"]
    if not out.get("source_count") or not out["source_urls"]:
        raise ValueError(f"quarantine removed the last source of {key}")
    if bad(row.get("detail_url")):
        out.pop("detail_url")
    if bad(row.get("hardware_evidence_url")):
        out.pop("hardware_evidence_url")
        for name in ac.HARDWARE:
            if not row.get("hardware_evidence", {}).get(name):
                out[name] = "未知"
    out["hardware_evidence"] = dict(row.get("hardware_evidence", {}))
    for name, fact in row.get("hardware_evidence", {}).items():
        if bad_fact(fact):
            del out["hardware_evidence"][name]
            out[name] = "未知"
    out["field_evidence"] = dict(fields)
    out["conflicts"] = dict(row.get("conflicts", {}))
    for field, facts in fields.items():
        kept = [f for f in facts if not bad_fact(f)]
        if len(kept) == len(facts):
            continue
        out["field_evidence"][field] = kept
        if field not in ac.FIELDS:
            continue
        out["conflicts"].pop(field, None)
        out.pop(field, None)
        out.pop(field + "_raw", None)
        value, fact, conflicts = ac.resolve_reading(field, kept, key, row.get("brand"))
        if value is not None:
            out[field] = value
            out[field + "_raw"] = fact.get("raw", value)
        if conflicts:
            out["conflicts"][field] = conflicts
    if not ac.check_publication(dict(out))[0]:
        raise ValueError(f"quarantine invalidates the admission evidence for {key}")
    return out

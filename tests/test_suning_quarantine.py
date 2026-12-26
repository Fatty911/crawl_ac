"""Suning revocations must survive ingestion, historical recovery and publication."""

from copy import deepcopy
import json
import sys

import pytest

from scripts import merge_data as ac
from scripts import preserve_publish_baseline as baseline
from scripts import suning_quarantine as quarantine
from scripts.audit_pages_payload import audit_payload
from scripts.verify_publish_superset import regressions


MODEL = "KFR-35GW/BASE@V1"
PEER = "KFR-35GW/BASE@V2"
KEY = ac.normalize_model_identity(MODEL)
JD = "https://item.jd.com/123.html"
SUN = "https://product.suning.com/0000/123.html"
OTHER = "https://product.suning.com/0000/456.html"


@pytest.fixture(autouse=True)
def isolated_state(tmp_path, monkeypatch):
    monkeypatch.setattr(quarantine, "STATE", tmp_path / "quarantined.jsonl")
    monkeypatch.setattr(baseline, "legacy_observations", lambda: {})


def observation(source, url, *, sku="123", model=MODEL, **extra):
    return dict(source=source, source_product_id=sku, model=model, brand="格力",
                source_url=url, source_rank=2, **extra)


def eligible(source="JD", url=JD, **kwargs):
    return observation(source, url, ac_type="壁挂式", inverter=True, apf=5.4, **kwargs)


def published(*rows):
    return ac.merge_group(ac.identity_of(rows[0]), list(rows))


def payload(*items, receipts=()):
    return {"items": list(items), "count": len(items),
            "pipeline": {"suning_quarantine": quarantine.entries(receipts)}}


def test_receipt_revokes_only_source_sku_and_misbound_model_url():
    receipt = observation("Suning", OTHER + "?tracking=123", model="KFR-35GW/BASE", title=MODEL)
    records = quarantine.entries([receipt, receipt])
    assert records == [{"source": "Suning", "source_product_id": "123", "model": KEY, "source_url": OTHER}]
    assert quarantine.revoked(KEY, SUN, records)
    assert quarantine.revoked(KEY, OTHER + "#details", records)
    assert not quarantine.revoked(ac.normalize_model_identity(PEER), OTHER, records)
    assert not quarantine.revoked(KEY, JD, records)
    with pytest.raises(ValueError):
        quarantine.entries([observation("JD", JD)])


@pytest.mark.parametrize("sun_url", [SUN, SUN.replace("product.suning.com", "PRODUCT.SUNING.COM")])
def test_known_sku_revokes_all_dependent_fields_but_keeps_same_number_jd(sun_url):
    source = observation("Suning", sun_url, price=2399, detail_url=sun_url)
    assert ac.suning_sku_linked(source)
    row = published(eligible(), source)
    row["coil_rows"] = "双排"
    row["hardware_evidence_url"] = sun_url
    row["hardware_evidence"] = {
        "coil_rows": {"model": MODEL, "value": "双排", "url": sun_url},
    }
    before = deepcopy(row)
    result = quarantine.clean(row, quarantine.entries([source]))
    assert row == before
    assert result["source_count"] == 1 and result["atomic_source_names"] == ["JD"]
    assert result["source_urls"] == [JD]
    assert [(r["source"], r["id"]) for r in result["source_records"]] == [("JD", "123")]
    assert result["source_ranks"] == [{"source": "JD", "rank": 2}]
    assert result["coil_rows"] == "未知" and not result["hardware_evidence"]
    assert not {"price", "price_raw", "detail_url", "hardware_evidence_url"} & result.keys()
    assert sun_url not in json.dumps(result)
    assert audit_payload(payload(result, receipts=[source])) == []


def test_cross_supplier_bad_link_never_removes_legitimate_jd_or_keeps_suning_readings():
    wrong = observation("Suning", JD, price=2700)
    receipts = quarantine.entries([wrong])
    row = published(eligible(price=2400), wrong)
    result = quarantine.clean(row, receipts)
    assert result["source_urls"] == [JD]
    assert result["atomic_source_names"] == ["JD"]
    assert result["price"] == 2400 and "price" not in result["conflicts"]
    assert [f["source"] for f in result["field_evidence"]["price"]] == ["JD"]
    with pytest.raises(ValueError):
        quarantine.clean(published(observation("JD", JD), eligible("Suning", JD)), receipts)


@pytest.mark.parametrize("origin", ["candidate", "baseline", "local"])
def test_historical_backfill_carries_receipts_and_retains_the_actual_owner(origin):
    wrong = observation("Suning", OTHER, price=2199)
    owner = published(eligible("Suning", OTHER, sku="456", model=PEER))
    old = payload(published(eligible(), wrong), owner,
                  receipts=[wrong] if origin == "baseline" else [])
    candidate = payload(receipts=[wrong] if origin == "candidate" else [])
    if origin == "local":
        quarantine.STATE.write_text(json.dumps(wrong) + "\n", encoding="utf-8")
    result = baseline.preserve(candidate, old)
    assert quarantine.ledger(result) == quarantine.entries([wrong])
    assert result["count"] == 2
    first, second = result["items"]
    assert first["source_urls"] == [JD] and "price" not in first
    assert second["source_urls"] == [OTHER] and second["atomic_source_names"] == ["Suning"]
    assert audit_payload(result, old) == [] and regressions(old, result) == []
    # A later stale candidate cannot add the withdrawn association back, even on
    # another machine with no checkout-local quarantine file.
    quarantine.STATE.unlink(missing_ok=True)
    rerun = baseline.preserve(payload(old["items"][0]), result)
    assert rerun["items"][0]["source_urls"] == [JD]
    assert quarantine.ledger(rerun) == quarantine.ledger(result)
    assert audit_payload(rerun, result) == []


def test_historical_hardware_cache_cannot_reintroduce_a_retired_link():
    old = payload(published(eligible(), observation("Suning", SUN)))
    receipts = [observation("Suning", SUN)]
    cache = {KEY: {"model": MODEL, "hardware_evidence": {
        "throttle_type": {"value": "电子膨胀阀", "model": MODEL, "url": SUN}
    }}}
    result = baseline.preserve(payload(receipts=receipts), old, cache)
    item = result["items"][0]
    assert item["throttle_type"] == "未知" and not item["hardware_evidence"]
    assert SUN not in json.dumps(item)
    assert audit_payload(result, old) == []


def test_quarantine_cannot_waive_last_source_or_required_reading():
    sun = eligible("Suning", SUN)
    retired = payload(receipts=[sun])
    with pytest.raises(ValueError):
        baseline.preserve(retired, payload(published(sun)))
    with pytest.raises(ValueError):
        baseline.preserve(retired, payload(published(observation("JD", JD), sun)))


@pytest.mark.parametrize("detail_present", [True, False])
def test_legacy_gate_values_cannot_be_reassigned_to_a_different_url(detail_present):
    sun = eligible("Suning", SUN)
    historical = published(sun, observation("JD", JD))
    historical.pop("field_evidence")
    historical["source_urls"] = [SUN, JD]
    if detail_present:
        historical["detail_url"] = SUN
    with pytest.raises(ValueError):
        baseline.preserve(payload(receipts=[sun]), payload(historical))


def test_legacy_independent_detail_remains_a_valid_anchor():
    sun = observation("Suning", SUN)
    historical = published(eligible(), sun)
    historical.pop("field_evidence")
    historical["detail_url"] = JD
    historical["source_urls"] = [SUN, JD]
    result = baseline.preserve(payload(receipts=[sun]), payload(historical))
    item = result["items"][0]
    assert item["source_urls"] == [JD]
    assert all(item["field_evidence"][name][0]["url"] == JD for name in ac.HARD_FIELDS)
    assert not audit_payload(result)


def test_other_suning_sku_for_same_model_keeps_its_valid_measurement():
    retired = observation("Suning", SUN, price=2700)
    active = observation("Suning", OTHER, sku="456", price=2900)
    old = payload(published(eligible(), active, retired))
    result = baseline.preserve(payload(receipts=[retired]), old)
    item = result["items"][0]
    assert item["source_count"] == 2 and set(item["source_urls"]) == {JD, OTHER}
    assert item["price"] == 2900 and "price" not in item["conflicts"]
    assert not audit_payload(result, old)


def test_publication_checks_reject_restored_links_dropped_receipts_and_other_losses():
    sun = observation("Suning", SUN)
    old = payload(published(eligible(), sun), published(eligible("Suning", OTHER, sku="456", model=PEER)))
    result = baseline.preserve(payload(receipts=[sun]), old)
    assert not regressions(old, result)
    assert not audit_payload(result, old)
    restored = deepcopy(result)
    restored["items"][0]["source_urls"].append(SUN)
    assert regressions(result, restored)
    assert audit_payload(restored, result)
    dropped = deepcopy(result)
    dropped["pipeline"]["suning_quarantine"] = []
    assert regressions(result, dropped) and audit_payload(dropped, result)
    lost = payload(result["items"][0], receipts=[sun])
    assert regressions(result, lost) and audit_payload(lost, result)


def test_merge_cli_imports_scoped_receipts_before_baseline_arbitration(tmp_path, monkeypatch):
    bad = observation("Suning", SUN)
    old = payload(published(eligible(), bad))
    prior_path = tmp_path / "prior.json"
    prior_path.write_text(json.dumps(old), encoding="utf-8")
    raw_path = tmp_path / "sun.json"
    clean_rows = [eligible("Suning", f"https://product.suning.com/0000/{i}.html",
                           sku=str(i), model=f"KFR-35GW/S{i}") for i in range(200, 250)]
    raw_path.write_text(json.dumps({"source": "Suning", "items": [eligible("Suning", SUN), *clean_rows],
                                    "suning_quarantine": quarantine.entries([bad])}), encoding="utf-8")
    out = tmp_path / "candidate.json"
    monkeypatch.setattr(sys, "argv", ["merge_data", str(raw_path), "--baseline", str(prior_path),
                                     "--output", str(out), "--rejected-output", str(tmp_path / "rejected.json")])
    assert ac.main() == 0
    candidate = json.loads(out.read_bytes())
    assert quarantine.ledger(candidate) == quarantine.entries([bad])
    assert len(candidate["items"]) == 50
    assert all(ac.identity_of(row) != KEY for row in candidate["items"])
    result = baseline.preserve(candidate, old)
    assert result["count"] == 51
    assert next(r for r in result["items"] if ac.identity_of(r) == KEY)["source_urls"] == [JD]
    assert audit_payload(result, old) == []
    raw_path.write_text(json.dumps({"items": [eligible()], "suning_quarantine": quarantine.entries([bad])}),
                        encoding="utf-8")
    with pytest.raises(ValueError):
        ac.load_source_artifact(raw_path, [])

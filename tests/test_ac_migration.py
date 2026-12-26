"""Regression cases from legacy identity, filter and evidence migrations."""
import json
import sys
from pathlib import Path

import pytest

from scripts import merge_data as ac
from scripts.ai_extract_hardware import _parse_hardware
from scripts.audit_pages_payload import audit_payload
from scripts.preserve_publish_baseline import preserve
from scripts.verify_publish_superset import regressions


def sample(**changes):
    return dict({"model": "KFR-35GW/81@U1-Gn", "ac_type": "壁挂式", "inverter": True,
                 "brand": "海尔", "apf": 5.3, "source": "PConline",
                 "source_url": "https://product.pconline.com.cn/air_condition/haier/123.html"}, **changes)


def group(*rows):
    return ac.merge_group(ac.identity_of(rows[0]), list(rows))


def test_identity_and_aliases():
    assert ac.identity_of(sample()) != ac.identity_of(sample(model="KFR-35GW/81@U1-La"))
    assert ac.normalize_model_identity("KFR-51LW/N8HB1") == "kfr51lw/n8hb1"
    assert ac.normalize_model_identity("KFR-35GW/Q6S+R1") == "kfr35gw/q6s+r1"
    assert ac.normalize_model_identity("KFR-35GW") == ""
    assert ac.normalize_brand("MIDEA") == "美的"


@pytest.mark.parametrize("bad", ["5.30/4.1", "EER=5.3", "无APF 5", float("nan"), float("inf"), "4.999"])
def test_invalid_apf(bad):
    assert not ac.check_publication(sample(apf=bad))[0]


def test_conflict_never_depends_on_input_order_and_matched_official_wins():
    one = sample(cooling_power="0.81kW")
    two = sample(source="ZOL", apf=4.8, cooling_power="810W", source_url="https://detail.zol.com.cn/ac/2")
    left, right = group(one, two), group(two, one)
    assert left == right and left["conflicts"] == {"apf": [4.8, 5.3]}
    assert not ac.check_publication(left)[0]
    fake = sample(source="Gree", source_url="https://gree.com.cn.example.org/5")
    assert not ac.check_publication(group(one, two, fake))[0]
    official = sample(source="Gree", source_url="https://www.gree.com.cn/cmsProduct/view/5", apf="5.1", brand="格力")
    resolved = group(dict(one, brand="格力"), dict(two, brand="格力"), official)
    assert ac.check_publication(resolved)[0] and resolved["apf"] == 5.1
    assert len(resolved["field_evidence"]["apf"]) == 3


def test_no_lost_sources_or_duplicated_keys_and_conflict_stays_unknown():
    first = group(sample(model="KFR-35GW/FNhAj-B1"))
    second = group(sample(model=first["model"], source="ZOL", source_url="https://detail.zol.com.cn/ac/2"))
    for i, row in enumerate((first, second)):
        row["identity_key"] += "-b1" if i else ""
        row["coil_rows"] = ("双排", "单排")[i]
        row["hardware_evidence_url"] = f"https://example.org/review/{i}"
    baseline = {"items": [first, second]}
    result = preserve({"items": []}, baseline)
    assert result["count"] == 1
    item = result["items"][0]
    assert item["source_count"] == 2 and len(item["source_urls"]) == 2
    assert item["coil_rows"] == "未知" and set(item["conflicts"]["coil_rows"]) == {"单排", "双排"}
    assert audit_payload(result, baseline) == []
    assert preserve({"items": []}, result)["items"] == result["items"]
    item["source_urls"].pop()
    assert regressions(baseline, result)


def test_rejected_cache_cannot_claim_hardware():
    row = group(sample())
    for cache in ({"coil_rows": "双排", "model": row["model"], "final": False},
                  {"coil_rows": "双排", "model": "KFR-35GW/81@U1-La", "evidence_url": "https://x.org/1"}):
        result = preserve({"items": [row]}, None, {row["identity_key"]: cache})
        assert result["items"][0]["coil_rows"] == "未知"
        result["items"][0]["coil_rows"] = "双排"
        assert any("evidence for coil_rows" in e for e in audit_payload(result))


def test_hardware_requires_literal_bound_positive_quote():
    model, url = sample()["model"], "https://example.org/a"
    for phrase, good in [("采用双排铜管", True), ("不确定是否双排", False), ("不是双排", False)]:
        quote = model + phrase
        answer = json.dumps({"coil_rows": {"quote": quote, "value": "双排", "url": url}})
        assert bool(_parse_hardware(answer, model, {url: quote})) == good
        assert not _parse_hardware(answer, model, {url: "missing"})
        assert not _parse_hardware(answer, model + "A", {url: quote})


def test_jd_channels_combine_and_small_artifacts_fail(tmp_path, monkeypatch):
    one, two = tmp_path / "regular", tmp_path / "tower"
    for channel, path in enumerate((one, two)):
        rows = [sample(source="JD", model=f"KFR-35GW/J{i + 50 * channel}",
                       source_url=f"https://item.jd.com/{1000 + i + 50 * channel}.html") for i in range(50)]
        path.write_text(json.dumps({"items": rows}))
    output = tmp_path / "out"
    monkeypatch.setattr(sys, "argv", ["merge", str(one), str(two), "--output", str(output),
                                     "--rejected-output", str(tmp_path / "reject"), "--min-source-records", "5"])
    assert ac.main() == 0 and json.loads(output.read_bytes())["count"] == 100
    two.write_text(json.dumps({"items": [sample(source="Gree")] * 49}))
    assert ac.main() != 0
    assert group(sample(), sample())["source_count"] == 1


def test_migration_uses_only_individually_qualified_children(monkeypatch):
    import scripts.preserve_publish_baseline as migration

    bad = sample(apf=None)
    good = sample(model="KFR-35GW/81@U1-La", source_url="https://example.org/2")
    lookup = {r["source_url"]: r for r in [good, bad]}
    monkeypatch.setattr(migration, "legacy_observations", lambda: lookup)
    base = {"items": [sample(identity_key="kfr35gw/81", source_urls=list(lookup))]}
    recovered = preserve({"items": []}, base)
    assert [i["model"] for i in recovered["items"]] == [good["model"]]
    assert recovered["pipeline"]["migrations"][0]["unverified"] == [ac.identity_of(bad)]
    assert audit_payload(recovered, base) == []
    assert regressions(base, {"items": []})
    del lookup[bad["source_url"]]
    with pytest.raises(ValueError, match="incomplete"):
        preserve({"items": []}, base)


def test_hardware_progress_does_not_spend_quota_on_cached_or_cooling_items(monkeypatch, tmp_path):
    from scripts import ai_extract_hardware as hw
    rows = [group(sample(model=f"KFR-35GW/A{n}")) for n in range(3)]
    file = tmp_path / "cache.json"
    monkeypatch.setattr(hw, "CACHE_FILE", file)
    file.write_text(json.dumps({
        rows[0]["identity_key"]: {"model": rows[0]["model"], "evidence_url": "https://example.org/1",
                                  "coil_rows": "单排", "throttle_type": "毛细管"},
        rows[1]["identity_key"]: {"retry_after": 9999999999},
    }))
    calls = []

    def agent(model, docs, budget):
        calls.append(model)
        assert 0 < budget.remaining() <= 10
        return {"coil_rows": {"model": model, "url": "https://example.org/a", "value": "双排"}}, "checked"

    monkeypatch.setattr(hw, "_request", agent)
    assert hw.process_items(rows, 1, 15, documents={r["identity_key"]: {"a": "b"} for r in rows}) == 1
    assert calls == [rows[2]["model"]]
    assert rows[0]["throttle_type"] == "毛细管"
    assert rows[2]["coil_rows"] == "双排" and rows[2]["throttle_type"] == "未知"


def test_daily_gap_observation_requires_a_material_change():
    from scripts.collect_sources import improves
    previous = group(sample())
    assert not improves(group(sample(checked_at="2026-12-20")), previous)
    assert improves(group(sample(air_flow=720)), previous)
    assert improves(group(sample(source_url="https://example.org/new")), previous)


@pytest.mark.parametrize("marker", ["+", "@"])
def test_incomplete_legacy_variants_do_not_inherit_aggregate_facts(monkeypatch, marker):
    from scripts import preserve_publish_baseline as migration
    original = sample(model="KFR-35GW/81" + marker + "U1", detail_url="https://example.org/spec/1")
    monkeypatch.setattr(migration, "legacy_observations", lambda: {original["source_url"]: original})
    missing = "https://item.jd.com/123.html"
    row = dict(original, identity_key="kfr35gw/81", source_urls=[original["source_url"], missing])
    with pytest.raises(ValueError, match="incomplete"):
        preserve({"items": []}, {"items": [row]})
    orphan = "https://product.suning.com/123/456.html"
    row.update(source_urls=[original["source_url"], orphan], price=1234, coil_rows="单排")
    migrated = preserve({"items": []}, {"items": [row]})
    recovered = migrated["items"][0]
    assert recovered["source_urls"] == [original["source_url"]]
    assert recovered["atomic_source_names"] == ["PConline"] and "price" not in recovered
    assert recovered["coil_rows"] == "未知"
    assert migrated["pipeline"]["migrations"][0]["unassigned_urls"] == [orphan]
    row["apf"] = 5.7
    with pytest.raises(ValueError, match="incomplete"):
        preserve({"items": []}, {"items": [row]})


def test_legacy_snapshot_includes_jd_and_restores_variant_from_title(tmp_path, monkeypatch):
    from scripts import preserve_publish_baseline as migration
    monkeypatch.setattr(migration, "__file__", str(tmp_path / "scripts/preserve_publish_baseline.py"))
    path = tmp_path / "crawl_state/jd/enriched.jsonl"
    path.parent.mkdir(parents=True)
    row = sample(source="JD", model="KFR-35GW/81", title="海尔 KFR-35GW/81+R1(SE) 挂机",
                 source_url="https://item.jd.com/123.html")
    path.write_text(json.dumps(row), encoding="utf-8")
    restored = migration.legacy_observations.__wrapped__()[row["source_url"]]
    assert ac.identity_of(restored) == "kfr35gw/81+r1(se)"


def test_remerge_resolves_historical_official_value_against_new_nonofficial_observation():
    old = group(sample(brand="格力", source="Gree", apf="5.10", air_flow=650,
                       source_url="https://www.gree.com.cn/cmsProduct/view/415"))
    other = group(sample(brand="格力", apf=5.4, air_flow=700))
    for newer, older in ((old, other), (other, old)):
        merged = preserve({"items": [newer]}, {"items": [older]})
        row = merged["items"][0]
        assert (row["apf"], row["apf_raw"], row["air_flow"]) == (5.1, "5.10", 650)
        assert "apf" not in row["conflicts"] and "air_flow" not in row["conflicts"]
        assert len(row["field_evidence"]["apf"]) == 2
        assert not audit_payload(merged)
        assert preserve({"items": []}, merged)["items"] == merged["items"]
        row["apf"] = 5.4
        assert any("apf disagrees" in error for error in audit_payload(merged))


def test_hard_conflict_across_cycles_is_blocked_without_one_official_verdict():
    for source, url in [("PConline", "https://product.pconline.com.cn/air_condition/gree/1.html"),
                        ("Gree", "https://www.gree.com.cn/cmsProduct/view/123")]:
        previous = group(sample(source=source, source_url=url, apf=5.2, brand="格力"))
        now = group(sample(source=source, source_url=url, apf=5.4, brand="格力"))
        with pytest.raises(ValueError, match="apf"):
            preserve({"items": [now]}, {"items": [previous]})
        now["field_evidence"]["apf"] += previous["field_evidence"]["apf"]
        assert any("unresolved" in error for error in audit_payload({"items": [now]}))


def test_history_keeps_soft_disputes_and_rejects_mismatched_official_models():
    old = group(sample(air_flow=710))
    fresh = group(sample(air_flow=700))
    result = preserve({"items": [fresh]}, {"items": [old]})
    assert result["items"][0]["conflicts"]["air_flow"] == [700, 710]
    assert not audit_payload(result)
    old["field_evidence"]["apf"][0]["model"] = "KFR-35GW/OTHER"
    assert any("mismatched" in error for error in audit_payload({"items": [old]}))


def test_truncated_title_fix_applies_at_every_merge_entrypoint():
    for marker in ("+", "@"):
        model = "KFR-35GW/81" + marker + "U1-Gn"
        row = sample(model="KFR-35GW/81", title="海尔 " + model + " 挂机")
        assert ac.precise_model(row) == model
        merged = group(row)
        assert merged["model"] == model
        assert merged["field_evidence"]["apf"][0]["model"] == model
        assert not audit_payload({"items": [merged]})
    assert ac.normalize_model_identity("TCL KFR-35GW/JF1Ta+B1(新)") == "kfr35gw/jf1ta"
    assert ac.normalize_model_identity("ASQG12LMCA(KFR-35GW/Bpma)") == "kfr35gw/bpma"
    assert ac.identity_of(sample(title="KFR-35GW/81@U1-La")) == "kfr35gw/81@u1-gn"


def test_source_grades_horsepower_and_brand_in_published_vocabulary():
    for original, expected in [("二级能效", "2级"), ("新三级", "3级"), ("新二级能效", "2级"),
                               ("３级", "3级"), ("超一级能效", "超一级"), ("5级", "5级")]:
        assert ac.normalize_energy_grade(original) == expected
    assert ac.normalize_hp("大1.0") == "大1匹"
    assert ac.normalize_hp("1.5hp") == "1.5匹"
    assert ac.normalize_brand("富士通将军ASQG12LMCA") == "富士通将军"
    assert ac.normalize_brand("Mitsubishi") == "三菱"
    assert ac.normalize_brand("Mitsubishi Electric") == "三菱电机"


@pytest.mark.parametrize("wrapped,model", [
    ("ASQG12LMCA(KFR-35GW/Bpma)", "KFR-35GW/Bpma"),
    ("富士通将军（KFR-35GW/Bpma）", "KFR-35GW/Bpma"),
    ("格力(KFR-35GW/(35504)FNhAa-B1(WIFI))", "KFR-35GW/(35504)FNhAa-B1(WIFI)"),
    ("TCL KFR-35GW/JF1Ta+B1(新)", "KFR-35GW/JF1Ta+B1"),
])
def test_model_token_and_key_round_trip(wrapped, model):
    for record in ({"title": wrapped}, {"model": wrapped}):
        assert ac.precise_model(record) == model
        key = ac.identity_of(record)
        assert key == ac.normalize_model_identity(model) == ac.normalize_model_identity(wrapped)
        assert ac.verified_hardware("coil_rows", {"model": model, "value": "双排",
                                               "url": "https://example.org/proof"}, key)


def test_zero_gaps_is_a_successful_noop_without_stale_publish_marker(tmp_path, monkeypatch):
    from scripts import collect_sources as collect
    monkeypatch.chdir(tmp_path)
    work = tmp_path / "data/work"
    work.mkdir(parents=True)
    marker = work / "inputs.json"
    marker.write_text("stale")
    counts = dict(JD=0, ZOL=0, PConline=0, Suning=0)
    plan = work / "gap-plan.json"
    plan.write_text(json.dumps({"by_source": counts}))
    monkeypatch.setattr(collect.subprocess, "run", lambda *a, **kw: pytest.fail("unexpected crawl"))
    collect.acquire("gaps", tmp_path)
    assert not marker.exists()
    del counts["JD"]
    plan.write_text(json.dumps({"by_source": counts}))
    with pytest.raises(ValueError, match="invalid source"):
        collect.acquire("gaps", tmp_path)


def test_merge_entrypoint_applies_previous_official_before_rejecting_new_conflict(tmp_path, monkeypatch):
    base = tmp_path / "baseline"
    raw = tmp_path / "source"
    output = tmp_path / "output"
    reject = tmp_path / "rejected"
    official = group(sample(source="Gree", brand="格力", apf=5.1,
                            source_url="https://www.gree.com.cn/cmsProduct/view/415"))
    base.write_text(json.dumps({"items": [official]}))
    left, right = sample(brand="格力", apf=4.8), sample(brand="格力", apf=5.4)
    others = [sample(brand="格力", model=f"KFR-35GW/BATCH{n:03}",
                     source_url=f"https://example.org/{n}") for n in range(48)]
    monkeypatch.setattr(sys, "argv", ["merge", str(raw), "--baseline", str(base),
                        "--output", str(output), "--rejected-output", str(reject)])
    for pair in ([left, right], [right, left]):
        raw.write_text(json.dumps({"items": [*pair, *others]}))
        assert ac.main() == 0
        found = [r for r in json.loads(output.read_bytes())["items"]
                 if r["identity_key"] == official["identity_key"]]
        assert len(found) == 1 and found[0]["apf"] == 5.1
        assert "apf" not in found[0]["conflicts"]
        assert {f["value"] for f in found[0]["field_evidence"]["apf"]} == {4.8, 5.1, 5.4}
        assert json.loads(reject.read_bytes())["count"] == 0
    base.write_text(json.dumps({"items": [group(sample(brand="格力", apf=5.1))]}))
    output.unlink()
    assert ac.main() != 0 and not output.exists()
    denied = json.loads(reject.read_bytes())["items"]
    assert len(denied) == 1 and set(denied[0]["conflicts"]["apf"]) == {4.8, 5.1, 5.4}


def test_pconline_parameter_contract_includes_every_non_identity_spec():
    from scripts.crawl_pconline import SPEC_FIELD_MAP, LIST_SPEC_FIELD_MAP
    fields = set(SPEC_FIELD_MAP.values()) | set(LIST_SPEC_FIELD_MAP.values())
    assert fields - set(ac.FIELDS) == {"model"}
    config = json.loads((Path(__file__).parents[1] / "config/filter_conditions.json").read_bytes())
    visible = set(config["columns"]) | set(config["extra_columns"]) | {r["key"] for r in config["sort_fields"]}
    assert set(ac.FIELDS) <= visible


def test_each_parameter_keeps_distinct_values_and_links_across_remerge():
    from scripts.crawl_pconline import normalize_specs
    from scripts.crawl_gap import map_detail_specs
    first = normalize_specs({"系列名称": "A系列", "扫风方式": "上下扫风", "冷暖类型": "冷暖型",
                             "电源性能": "220V/50Hz", "机身颜色": "白", "室内机质量": "10kg", "室外机质量": "28kg"})
    second = map_detail_specs(sample(source="ZOL", source_url="https://detail.zol.com.cn/ac/21"),
                              {"系列名称": "B系列", "扫风方式": "左右扫风", "冷暖类型": "单冷型",
                               "电源性能": "380V/50Hz", "机身颜色": "灰", "室内机质量": "11公斤",
                               "室外机质量": "29000g"})
    fresh = sample(**first)
    together = group(fresh, second)
    result = preserve({"items": [group(fresh)]}, {"items": [group(second)]})
    for merged in (together, result["items"][0]):
        for field in ("series", "swing_mode", "cool_heat_type", "power_spec", "color",
                      "indoor_weight", "outdoor_weight"):
            assert len(merged["conflicts"][field]) == 2
            facts = merged["field_evidence"][field]
            assert {f["url"] for f in facts} == {fresh["source_url"], second["source_url"]}
            assert all(f["raw"] for f in facts)
        assert set(merged["conflicts"]["outdoor_weight"]) == {28, 29}
        assert "swing" not in merged
    assert result["items"][0]["swing_mode"] == "上下扫风"
    assert preserve({"items": []}, result)["items"] == result["items"]
    same = group(fresh, dict(second, indoor_weight="10000g"))
    assert "indoor_weight" not in same["conflicts"]


def test_explicit_official_swing_beats_conflicting_later_listing():
    old = group(sample(brand="格力", source="Gree", source_url="https://www.gree.com.cn/cmsProduct/view/5",
                       swing_mode="上下左右"))
    fresh = group(sample(brand="格力", swing_mode="上下"))
    updated = preserve({"items": [fresh]}, {"items": [old]})["items"][0]
    assert updated["swing_mode"] == "上下左右"
    assert len(updated["field_evidence"]["swing_mode"]) == 2
    assert "swing_mode" not in updated["conflicts"]


def test_preserve_distinguishing_efficiency_versions_and_explicit_set_codes():
    for suffix in ("-B3", "+B2", "(B3)", "套机A"):
        model = "KFR-35GW/ABC"
        assert ac.identity_of({"model": model + suffix}) != ac.identity_of({"model": model})
        assert ac.normalize_model_identity(model + suffix) == ac.identity_of(
            {"model": model, "title": "海尔" + model + suffix} if suffix.startswith(("套机", "+"))
            else {"model": model + suffix})
    assert ac.catalogue_brand(sample(brand="海尔", title="海尔智家统帅空调 KFR-35GW/ABC")) == "统帅"
    assert ac.catalogue_brand(sample(brand="海尔", title="海尔空调，可配统帅遥控器")) == "海尔"


def test_parent_name_requires_two_bound_listings_and_matching_independent_ratings():
    model = "KFR-72LW/N8HA1"
    primary = sample(model=model, brand="华凌", brand_slug="wahin", cooling_power=1970, cooling_capacity=7210,
                     source_url="https://product.pconline.com.cn/air_condition/wahin/1282650.html",
                     detail_url="https://product.pconline.com.cn/air_condition/wahin/1282650_detail.html")
    cards = [sample(source="ZOL", model=model, brand=name, title=name + model,
                    source_url=f"https://detail.zol.com.cn/air-condition/index{n}.shtml",
                    zol_specs={"制冷量": "7210W", "制冷功率": "1970W"})
             for n, name in enumerate(("美的", "华凌"), 1)]
    baseline = group(primary, cards[1])
    baseline["source_urls"].append(cards[0]["source_url"])
    key = ac.identity_of(primary)
    item = ac.merge_group(key, cards, baseline)
    assert item["brand"] == "华凌" and not item["conflicts"]
    assert item["brand_evidence"][0]["raw"] == "美的"
    assert not ac.check_publication(ac.merge_group(key, cards[:1], baseline))[0]
    assert not ac.check_publication(ac.merge_group(key, cards, None))[0]
    cards[0]["zol_specs"]["制冷功率"] = "2100W"
    assert not ac.check_publication(ac.merge_group(key, cards, baseline))[0]

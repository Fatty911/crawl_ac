"""A rejected update to a published model must not become a silent baseline refill."""
import json
import sys

import pytest

from scripts import merge_data as ac
from scripts.preserve_publish_baseline import preserve


PUBLISHED = "KFR-35GW/81@U1-La"
NEW = "KFR-35GW/81@U1-Gn"


def reading(model, source, number=1, **changes):
    urls = {"PConline": f"https://product.pconline.com.cn/air_condition/haier/{number}.html",
            "ZOL": f"https://detail.zol.com.cn/ac/{number}.html"}
    return {"source": source, "source_url": urls[source], "model": model, "brand": "海尔",
            "ac_type": "壁挂式", "inverter": True, "apf": 5.3, **changes}


def merge_cli(tmp_path, monkeypatch, *observations):
    old = reading(PUBLISHED, "PConline")
    baseline = {"items": [ac.merge_group(ac.identity_of(old), [old])]}
    prior = tmp_path / "baseline.json"
    prior.write_text(json.dumps(baseline), encoding="utf-8")
    output, rejected = tmp_path / "candidate.json", tmp_path / "rejected.json"
    artifacts = []
    for row in observations:
        source = row["source"]
        # Every artifact has 49 other eligible models. Neither a short artifact
        # nor a zero-accepted batch can explain a failure.
        others = [reading(f"KFR-35GW/GOOD{n:02d}", source, n) for n in range(2, 51)]
        path = tmp_path / f"{source}.json"
        path.write_text(json.dumps({"items": [row, *others]}), encoding="utf-8")
        artifacts.append(str(path))
    monkeypatch.setattr(sys, "argv", ["merge", *artifacts, "--baseline", str(prior),
                                     "--output", str(output), "--rejected-output", str(rejected)])
    status = ac.main()
    report = json.loads(rejected.read_bytes())
    assert report["count"] == len(report["items"]) == 1
    assert report["blocked"] == ([ac.identity_of(old)] if status else [])
    denied = report["items"][0]
    assert denied["reject_reasons"]
    return status, output, denied, baseline


@pytest.mark.parametrize("field,value", [
    ("apf", 5.5), ("ac_type", "立柜式"), ("inverter", False), ("brand", "美的"),
])
def test_published_hard_conflict_stops_batch(tmp_path, monkeypatch, field, value):
    row = reading(PUBLISHED, "ZOL", **{field: value})
    status, output, denied, baseline = merge_cli(tmp_path, monkeypatch, row)
    assert status != 0 and not output.exists()
    assert denied["identity_key"] == ac.identity_of(row)
    if field == "brand":
        assert {"brand", "model"} & denied["conflicts"].keys()
    else:
        assert set(denied["conflicts"][field]) == {reading(PUBLISHED, "PConline")[field], value}
    # An independently prepared candidate must not bypass the same rule at refill.
    incoming = ac.merge_group(ac.identity_of(row), [row])
    with pytest.raises(ValueError):
        preserve({"items": [incoming]}, baseline)


@pytest.mark.parametrize("model,raw", [(PUBLISHED, NEW), (NEW, PUBLISHED)])
def test_model_mismatch_blocks_when_either_identity_was_published(tmp_path, monkeypatch, model, raw):
    row = reading(model, "ZOL", model_raw=raw)
    status, output, denied, _ = merge_cli(tmp_path, monkeypatch, row)
    assert status != 0 and not output.exists()
    assert set(denied["conflicts"]["model"]) == {ac.normalize_model_identity(m) for m in (model, raw)}
    assert row["source_url"] in denied["source_urls"]


def test_new_model_conflict_does_not_block_unrelated_eligible_updates(tmp_path, monkeypatch):
    status, output, denied, baseline = merge_cli(
        tmp_path, monkeypatch, reading(NEW, "PConline", 55), reading(NEW, "ZOL", apf=5.5),
    )
    assert status == 0
    assert denied["identity_key"] == ac.normalize_model_identity(NEW)
    assert set(denied["conflicts"]["apf"]) == {5.3, 5.5}
    candidate = json.loads(output.read_bytes())
    expected = {ac.normalize_model_identity(f"KFR-35GW/GOOD{n:02d}") for n in range(2, 51)}
    assert {r["identity_key"] for r in candidate["items"]} == expected
    published = preserve(candidate, baseline)
    assert {r["identity_key"] for r in published["items"]} == expected | {ac.normalize_model_identity(PUBLISHED)}

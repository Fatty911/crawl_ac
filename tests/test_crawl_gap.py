import json
import sys
from types import SimpleNamespace

import pytest
import requests
from bs4 import BeautifulSoup

from scripts import crawl_gap, crawl_jd, crawl_jd_tower, crawl_pconline, crawl_suning, crawl_zol
from scripts.analyze_single_source import analyze
from scripts.crawl_runtime import Budget, Progress, read_jsonl, rewrite_jsonl
from scripts.merge_data import identity_of


def ac(variant, sku=100, apf=5.3):
    model = "KFR-35GW/" + variant
    return dict(model=model, identity_key=identity_of({"model": model}), ac_type="壁挂式",
                inverter=True, apf=apf, atomic_source_names=["JD", "ZOL"],
                source_urls=[f"https://item.jd.com/{sku}.html"])


def test_gaps_require_real_supplier_links_and_exact_prior_anchor():
    rows = [ac("M@A+1", 100), ac("M@A+2", 101), ac("M@A+3", 102), ac("X4", 104)]
    after = [dict(row, source_urls=row["source_urls"] + [
        f"https://detail.zol.com.cn/air-condition/index{idx}.shtml"
    ]) for idx, row in enumerate(rows[:3], 1000)]
    after[1]["source_urls"][0] = "https://item.jd.com/999.html"
    after[2]["source_urls"][1] = "https://detail.zol.com.cn.evil.test/air-condition/index1002.shtml"
    report = analyze({"items": after}, {"items": rows})
    assert report["previous"] == {"ambiguous": 0, "missing": 1, "unconfirmed": 1,
                                  "still_single": 1, "recovered": 1}
    assert report["recovered"] == [{"identity_key": "kfr35gw/m@a+1", "added": ["ZOL"]}]
    assert report["by_source"]["ZOL"] == 1
    assert "item.jd.com" not in json.dumps(report)


def test_priority_ignores_duplicate_and_ineligible_and_does_not_inflate_sources():
    rows = [ac("DUP"), ac("DUP"), ac("LOW", 107, 4.99), ac("MID", 101, 5), ac("HIGH", 102)]
    rows[-1]["source_urls"].append("https://item.jd.com/102.html?tracking=1")
    report = analyze({"items": rows})
    assert report["ambiguous"] == report["excluded"] == 1
    assert report["eligible"] == 2 and report["link_counts"] == {"1": 2}
    assert report["gaps"][0]["identity_key"] == "kfr35gw/high"
    with pytest.raises(ValueError):
        analyze({"items": []})


def set_plan(tmp_path, monkeypatch, *variants):
    path = tmp_path / "plan.json"
    path.write_text(json.dumps(analyze({"items": [ac(v, i) for i, v in enumerate(variants, 101)]})))
    monkeypatch.setenv("AC_GAP_PLAN", str(path))
    monkeypatch.setenv("AC_GAP_HOURLY_LIMIT", "1")


def test_search_terms_generated_only_from_exact_keys_and_cooled(tmp_path, monkeypatch):
    set_plan(tmp_path, monkeypatch, "N1@X+1", "N2")
    def run(stamp):
        return list(crawl_gap.search_targets("Suning", Progress.load(tmp_path), tmp_path, now=lambda: stamp))
    assert run(10000) == [("kfr35gw/n1@x+1", "KFR-35GW/N1@X+1")]
    assert run(10001) == []
    assert run(13600) == [("kfr35gw/n2", "KFR-35GW/N2")]


class Rotator:
    paused = False
    enabled = True

    def pause(self):
        self.paused = True

    def summary(self):
        return "test"

    def bind_session(self, session, budget):
        pass

    def save_stats(self):
        pass


def test_gap_budget_prioritizes_exact_model_and_replays_legacy_failures(tmp_path, monkeypatch):
    set_plan(tmp_path, monkeypatch, "FIRST", "SECOND")
    rows = [dict(model=f"KFR-35GW/{name}", source_product_id=str(idx))
            for idx, name in enumerate(("LAST", "SECOND", "FIRST"), 1)]
    rewrite_jsonl(tmp_path / "items.jsonl", rows)
    Progress(processed_ids=["1", "2", "3"]).save(tmp_path)
    seen = []

    def fetch(row):
        key = row["source_product_id"]
        seen.append(key)
        if key == "1" and len(seen) == 2:
            raise TimeoutError()
        return dict(row, detail_url=f"https://detail.zol.com.cn/1/{key}/param.shtml",
                    zol_specs={"变频/定频": "变频", "能效比": "5.3"})

    def run(stamp):
        return crawl_gap.enrich_catalogue("ZOL", crawl_gap.load_catalogue(tmp_path), tmp_path,
                                          Progress.load(tmp_path), Budget(60), fetch,
                                          Rotator(), now=lambda: stamp)
    result = run(10000)
    assert seen == ["3", "1"]
    assert result["deferred"] == result["timeout"] == result["gap_verified"] == 1
    assert Progress.load(tmp_path).processed_ids == ["3"]
    saved = read_jsonl(tmp_path / "enriched.jsonl")
    assert len(saved) == 1 and saved[0]["inverter"] is True and "apf" not in saved[0]
    assert run(10001)["cooldown"] == 1 and seen == ["3", "1"]
    run(13600)
    assert seen == ["3", "1", "2", "1"]
    assert not Progress.load(tmp_path).failures
    assert Progress.load(tmp_path).processed_ids == ["1", "2", "3"]


@pytest.mark.parametrize("failure", ["challenge", "limited", "denied", "empty", "model_mismatch"])
def test_failed_details_are_not_successes(tmp_path, monkeypatch, failure):
    monkeypatch.delenv("AC_GAP_PLAN", raising=False)
    row = dict(source_product_id="123", model="KFR-35GW/AA", detail_url="https://item.jd.com/123.html")

    def fetch(item):
        item["detail_url"] = "https://item.jd.com/123.html"
        if failure == "challenge":
            raise crawl_gap.DetailFailure("challenge")
        if failure in ("limited", "denied"):
            raise requests.HTTPError(response=SimpleNamespace(status_code=429 if failure == "limited" else 403))
        if failure == "model_mismatch":
            return dict(item, jd_specs={"产品型号": "KFR-35GW/BB"})
        return item

    rotator = Rotator()
    crawl_gap.enrich_catalogue("JD", [row], tmp_path, Progress(), Budget(60), fetch, rotator)
    saved = Progress.load(tmp_path)
    assert saved.processed_ids == [] and saved.failures["123"]["reason"] == failure
    assert rotator.paused == (failure in ("limited", "denied", "challenge"))
    assert not read_jsonl(tmp_path / "enriched.jsonl")


def test_jd_tower_bind_url_and_preserve_suffix():
    parsed = crawl_jd_tower.parse_title({"sku_id": "12345678901", "title": "空调 KFR-35GW/A1@P+MAX"})
    assert parsed["model"] == "KFR-35GW/A1@P+MAX"
    assert parsed["source_url"] == "https://item.jd.com/12345678901.html"


def test_minimum_cannot_be_lowered_even_for_partial_output(tmp_path, monkeypatch):
    out = tmp_path / "raw.json"
    monkeypatch.setattr(sys, "argv", ["jd", "--hotitem", "https://www.jd.com/hotitem/a.html",
                                     "--progress-dir", str(tmp_path), "--min-records", "1",
                                     "--output", str(out), "--max-pages", "1"])
    monkeypatch.delenv("AC_GAP_PLAN", raising=False)
    monkeypatch.setattr(crawl_jd, "make_rotator", Rotator)
    monkeypatch.setattr(crawl_jd, "get_html",
                        lambda _, url, **kw: (BeautifulSoup("<body>空调</body>", "html.parser"), url))
    monkeypatch.setattr(crawl_jd, "parse_search_page",
                        lambda *args: [{"source_product_id": "123", "model": "KFR-35GW/AA"}])
    assert crawl_jd.main() == 1
    assert not out.exists()
    assert "123" in Progress.load(tmp_path).failures


def test_negative_specs_do_not_become_positive():
    assert crawl_pconline.parse_inverter("非变频") is False
    assert crawl_pconline.parse_ac_type("吸顶式") not in ("壁挂式", "立柜式")
    assert crawl_pconline.parse_apf("5.1–5.8") is None
    assert crawl_suning.parse_card(BeautifulSoup(
        '<a href="https://product.suning.com.evil.test/1/123.html">KFR-35GW/AA</a>',
        "html.parser"), 1, 1) is None


@pytest.mark.parametrize("module,source", [(crawl_jd, "JD"), (crawl_zol, "ZOL"),
                                            (crawl_pconline, "PConline"), (crawl_suning, "Suning")])
def test_gap_only_never_sweeps_catalogue(module, source, tmp_path, monkeypatch):
    target = ac("TARGET@X+1")
    target["source_urls"] = ["https://product.suning.com/0000/345.html"] if source == "JD" else target["source_urls"]
    target["atomic_source_names"].append("Suning")
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps(analyze({"items": [target]})), encoding="utf-8")
    out = tmp_path / "result.json"
    monkeypatch.setenv("AC_GAP_ONLY", "1")
    monkeypatch.setenv("AC_GAP_PLAN", str(plan))
    monkeypatch.setattr(sys, "argv", ["crawl", "--progress-dir", str(tmp_path),
                                      "--output", str(out), "--time-budget", "60"])
    monkeypatch.setattr(module, "make_rotator", Rotator)
    rows = [dict(model=f"KFR-35GW/A{i}", source_product_id=str(i), source=source,
                 brand_slug="gree") for i in range(1, 51)]
    if source == "Suning":
        for row in rows:
            row["source_url"] = f"https://product.suning.com/0000/{row['source_product_id']}.html"
    rows[-1]["model"] = target["model"]
    rewrite_jsonl(tmp_path / "items.jsonl", rows)
    urls = []

    def get(session, url, **kwargs):
        urls.append(url)
        return BeautifulSoup({
            "JD": '<ul class="parameter2"><li>型号：KFR-35GW/TARGET@X+1</li></ul>',
            "ZOL": '<table><tr><th>变频/定频</th><td>变频</td></tr></table>',
            "PConline": '<table class="dtparams-table"><tr><th>能效等级</th><td>一级</td></tr></table>',
            "Suning": '<div class="product-box"><a href="//product.suning.com/0000/123.html">'
                      '空调 KFR-35GW/TARGET@X+1</a></div>',
        }[source], "html.parser"), url

    monkeypatch.setattr(module, "get_html", get)
    assert module.main() == 0
    assert len(urls) == 1
    result = json.loads(out.read_text(encoding="utf-8"))
    assert result["detail_results"]["gap_verified"] == 1
    assert len(result["items"]) >= 50
    assert result["items"][0]["checked_at"] is None
    assert Progress.load(tmp_path).current_page == 1
    if source == "Suning":
        assert "KFR-35GW%2FTARGET%40X%2B1" in urls[0]
        assert result["suning_quarantine"] == []
    else:
        assert "50" in urls[0]
        assert Progress.load(tmp_path).processed_ids == ["50"]


@pytest.mark.parametrize("suffix", ["@X+1", "+RA(PR)"])
def test_suning_rechecks_seen_sku_with_full_model_and_isolates_conflicts(tmp_path, monkeypatch, suffix):
    full = "KFR-35GW/BASE" + suffix
    set_plan(tmp_path, monkeypatch, "BASE" + suffix)
    out = tmp_path / "result.json"
    monkeypatch.setenv("AC_GAP_ONLY", "1")
    monkeypatch.setattr(sys, "argv", ["suning", "--progress-dir", str(tmp_path), "--output", str(out)])
    monkeypatch.setattr(crawl_suning, "make_rotator", Rotator)
    rows = [dict(model=f"KFR-35GW/A{i}", source_product_id=str(i), source="Suning",
                 checked_at="2025-01-01", source_url=f"https://product.suning.com/0000/{i}.html")
            for i in range(1, 54)]
    rows[0].update(model="KFR-35GW/BASE", title="旧商品 " + full, source_rank=4)
    rows[1].update(model="KFR-35GW/BASE@OTHER", title="不同型号 KFR-35GW/BASE@OTHER")
    rows[2].update(model=full, title=full)
    rows[3].update(model="KFR-35GW/REST", title="其他条目 KFR-35GW/REST+PRO")
    rows[4].update(model="KFR-35GW/BASE", title="真实基础型号 KFR-35GW/BASE")
    rows[5].update(model="KFR-35GW/BASE", title=full, source_url="https://product.suning.com/0000/999.html")
    rewrite_jsonl(tmp_path / "items.jsonl", rows)
    response = "".join(
        f'<div class="product-box"><a href="//product.suning.com/0000/{i}.html">'
        f'空调 {full}</a></div>' for i in (1, 2, 3, 5, 6)
    )
    monkeypatch.setattr(crawl_suning, "get_html",
                        lambda _, url, **kw: (BeautifulSoup(response, "html.parser"), url))
    assert crawl_suning.main() == 0
    result = json.loads(out.read_bytes())
    saved = read_jsonl(tmp_path / "items.jsonl")
    assert result["items"] == saved and len(saved) == 50
    counts = result["detail_results"]
    assert counts["added"] == 0 and counts["cache_models_repaired"] == 2
    assert counts["gap_verified"] == counts["repaired"] == counts["unchanged"] == 1
    assert counts["conflict"] == counts["quarantined"] == 3
    active = {r["source_product_id"]: r for r in saved}
    assert active["1"]["model"] == full and active["1"]["checked_at"] != rows[0]["checked_at"]
    assert active["1"]["source_rank"] == 4
    assert active["3"] == rows[2]
    assert active["4"]["model"] == "KFR-35GW/REST+PRO" and active["4"]["checked_at"] == "2025-01-01"
    isolated = read_jsonl(tmp_path / "quarantined.jsonl")
    assert {r["source_product_id"] for r in isolated} == {"2", "5", "6"}
    revocations = {r["source_product_id"]: r for r in result["suning_quarantine"]}
    assert set(revocations) == {"2", "5", "6"}
    assert all(r["source"] == "Suning" and set(r) <= {"source", "source_product_id", "model", "source_url"}
               for r in revocations.values())
    assert identity_of(revocations["6"]) == identity_of({"model": full})
    assert revocations["2"]["source_url"] == rows[1]["source_url"]
    for i in (1, 4, 5):
        assert rows[i] in isolated and str(i + 1) not in active
    # Run the same exact query once the previous reservation has expired.
    Progress().save(tmp_path)
    assert crawl_suning.main() == 0
    rerun = json.loads(out.read_bytes())
    assert rerun["items"] == saved
    assert rerun["suning_quarantine"] == result["suning_quarantine"]
    assert rerun["detail_results"]["gap_verified"] == 0
    assert read_jsonl(tmp_path / "quarantined.jsonl") == isolated


def test_suning_card_rejects_unrelated_titles_and_unfinished_suffixes():
    def parse(title, title_id=123):
        html = (f'<div class="product-box"><a class="sellPoint" href="//product.suning.com/0000/123.html">'
                f'{title}</a><div class="title-selling-point">'
                f'<a href="//product.suning.com/0000/{title_id}.html">{title}</a></div></div>')
        return crawl_suning.parse_card(BeautifulSoup(html, "html.parser"), 1, 1)
    assert parse("KFR-35GW/ABC@X", 999) is None
    assert parse("KFR-35GW/JF1Ta+B1(新)")["model"] == "KFR-35GW/JF1TA+B1"
    assert not parse("KFR-35GW/A@1 KFR-35GW/A@2")["model"]


@pytest.mark.parametrize("verified_count", [49, 50])
def test_suning_quarantines_misbound_old_rows_before_repair_or_threshold(tmp_path, monkeypatch, verified_count):
    """No search response is needed to isolate stale URLs, even on an ordinary run."""
    out = tmp_path / "result.json"
    monkeypatch.delenv("AC_GAP_PLAN", raising=False)
    monkeypatch.delenv("AC_GAP_ONLY", raising=False)
    monkeypatch.setattr(sys, "argv", ["suning", "--progress-dir", str(tmp_path), "--output", str(out)])
    monkeypatch.setattr(crawl_suning, "make_rotator", Rotator)
    monkeypatch.setattr(crawl_suning, "KEYWORDS", ["空调"])
    good = [dict(model=f"KFR-35GW/KEEP{i}", source_product_id=str(i), source="Suning",
                 checked_at="2025-01-01", source_url=f"https://product.suning.com/0000/{i}.html")
            for i in range(1, verified_count + 1)]
    stale = dict(source="Suning", source_product_id="123", model="KFR-35GW/BASE",
                 title="空调 KFR-35GW/BASE@V2", checked_at="2024-12-31")
    bad = [dict(stale, source_url="https://product.suning.com/0000/999.html?ref=/123.html"),
           dict(stale, source_product_id="124", source_url="https://item.jd.com/124.html"),
           dict(stale, source_product_id="125", source_url="https://product.suning.com.evil.org/1/125.html")]
    unknown = dict(stale, source_product_id="126")
    for row in [*bad, unknown]:
        snapshot = dict(row)
        assert not crawl_suning.repair_cached_model(row)
        assert row == snapshot
    rewrite_jsonl(tmp_path / "items.jsonl", [*good, *bad, unknown])
    html = '<div class="product-box"><a href="//product.suning.com/0000/123.html">KFR-35GW/BASE@V2</a></div>'
    monkeypatch.setattr(crawl_suning, "get_html",
                        lambda _, url, **kw: (BeautifulSoup(html, "html.parser"), url))
    assert crawl_suning.main() == (1 if verified_count < 50 else 0)
    assert read_jsonl(tmp_path / "quarantined.jsonl") == bad
    assert read_jsonl(tmp_path / "items.jsonl") == [*good, unknown]
    if verified_count < 50:
        assert not out.exists()
    else:
        payload = json.loads(out.read_bytes())
        assert payload["items"] == good
        assert payload["detail_results"]["pending_link"] == 1
        assert payload["detail_results"]["quarantined"] == 3
        assert payload["detail_results"]["gap_verified"] == 0
        retired = {r["source_product_id"]: r for r in payload["suning_quarantine"]}
        assert set(retired) == {"123", "124", "125"}
        assert retired["123"]["source_url"] == "https://product.suning.com/0000/999.html"
        assert all(r["model"] == "kfr35gw/base@v2" for r in retired.values())
        assert all("source_url" not in retired[k] for k in ("124", "125"))


def test_suning_unlinked_sku_requires_a_fresh_exact_card_and_rejects_conflicting_repair(tmp_path, monkeypatch):
    set_plan(tmp_path, monkeypatch, "BASE@X")
    out = tmp_path / "result.json"
    monkeypatch.setenv("AC_GAP_ONLY", "1")
    monkeypatch.setattr(sys, "argv", ["suning", "--progress-dir", str(tmp_path), "--output", str(out)])
    monkeypatch.setattr(crawl_suning, "make_rotator", Rotator)
    rows = [dict(model=f"KFR-35GW/A{i}", source_product_id=str(i), source="Suning",
                 checked_at="2025-01-01", source_url=f"https://product.suning.com/0000/{i}.html")
            for i in range(1, 52)]
    rows[0].update(model="KFR-35GW/BASE", title="空调 KFR-35GW/BASE@X", source_url=None)
    rows[1].update(model="KFR-35GW/BASE", title="空调 KFR-35GW/BASE@Y")
    rewrite_jsonl(tmp_path / "items.jsonl", rows)
    html = "".join(f'<div class="product-box"><a href="//product.suning.com/0000/{i}.html">'
                   f'空调 KFR-35GW/BASE@X</a></div>' for i in (1, 2))
    monkeypatch.setattr(crawl_suning, "get_html",
                        lambda _, url, **kw: (BeautifulSoup(html, "html.parser"), url))
    assert crawl_suning.main() == 0
    payload = json.loads(out.read_bytes())
    saved = read_jsonl(tmp_path / "items.jsonl")
    assert len(saved) == 50 and payload["items"] == saved
    assert saved[0]["model"] == "KFR-35GW/BASE@X"
    assert saved[0]["source_url"] == "https://product.suning.com/0000/1.html"
    assert payload["detail_results"]["gap_verified"] == 1
    assert read_jsonl(tmp_path / "quarantined.jsonl") == [rows[1]]


def test_suning_later_conflict_withdraws_earlier_success_from_both_files(tmp_path, monkeypatch):
    set_plan(tmp_path, monkeypatch, "BASE@X")
    out = tmp_path / "result.json"
    monkeypatch.delenv("AC_GAP_ONLY", raising=False)
    monkeypatch.setattr(sys, "argv", ["suning", "--progress-dir", str(tmp_path),
                                      "--max-pages", "1", "--output", str(out)])
    monkeypatch.setattr(crawl_suning, "make_rotator", Rotator)
    monkeypatch.setattr(crawl_suning, "KEYWORDS", ["空调"])
    rows = [dict(model=f"KFR-35GW/A{i}", source_product_id=str(i), source="Suning",
                 checked_at="2025-01-01", source_url=f"https://product.suning.com/0000/{i}.html")
            for i in range(1, 52)]
    rows[0].update(model="KFR-35GW/BASE", title="空调 KFR-35GW/BASE@X")
    rewrite_jsonl(tmp_path / "items.jsonl", rows)

    def get(session, url, **kwargs):
        model = "BASE@Y" if "pageNumber" in url else "BASE@X"
        html = ('<div class="product-box"><a href="//product.suning.com/0000/1.html">'
                f'空调 KFR-35GW/{model}</a></div>')
        return BeautifulSoup(html, "html.parser"), url

    monkeypatch.setattr(crawl_suning, "get_html", get)
    assert crawl_suning.main() == 0
    payload = json.loads(out.read_bytes())
    assert payload["items"] == read_jsonl(tmp_path / "items.jsonl") == rows[1:]
    assert payload["detail_results"]["gap_verified"] == payload["detail_results"]["repaired"] == 0
    assert read_jsonl(tmp_path / "quarantined.jsonl") == [rows[0]]
    assert len(payload["suning_quarantine"]) == 1
    assert identity_of(payload["suning_quarantine"][0]) == "kfr35gw/base@x"


def test_suning_prior_quarantine_unknown_model_keeps_only_scoped_evidence(tmp_path, monkeypatch):
    out = tmp_path / "result.json"
    monkeypatch.delenv("AC_GAP_PLAN", raising=False)
    monkeypatch.delenv("AC_GAP_ONLY", raising=False)
    monkeypatch.setattr(sys, "argv", ["suning", "--progress-dir", str(tmp_path), "--output", str(out)])
    monkeypatch.setattr(crawl_suning, "make_rotator", Rotator)
    monkeypatch.setattr(crawl_suning, "KEYWORDS", [])
    rows = [dict(source="Suning", source_product_id=str(i), model=f"KFR-35GW/KEEP{i}",
                 source_url=f"https://product.suning.com/0000/{i}.html") for i in range(1, 51)]
    isolated = [{"source": "Suning", "source_product_id": "555", "title": "型号无法确认",
                 "price": 2000, "checked_at": "2025-01-01", "note": "local-only"}]
    rewrite_jsonl(tmp_path / "items.jsonl", rows)
    rewrite_jsonl(tmp_path / "quarantined.jsonl", isolated)
    assert crawl_suning.main() == 0
    payload = json.loads(out.read_bytes())
    assert len(payload["items"]) == 50
    assert read_jsonl(tmp_path / "quarantined.jsonl") == isolated
    assert len(payload["suning_quarantine"]) == 1
    entry = payload["suning_quarantine"][0]
    assert entry["source"] == "Suning" and entry["source_product_id"] == "555"
    assert set(entry) <= {"source", "source_product_id", "model", "source_url"}
    assert not entry.get("model") and not entry.get("source_url")

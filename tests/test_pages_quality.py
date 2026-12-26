"""Keep live page checks in sync with crawler values after normalization."""
import pytest

from scripts import crawl_jd, crawl_midea, crawl_suning, crawl_zol, merge_data
from scripts.pages_verify import check_quality


def validated(**values):
    row = {"model": "KFR-35GW/AIVBp", "brand": "三菱", "apf": 5.3,
           "atomic_source_names": ["ZOL"], **values}
    checks = {}
    check_quality([row], checks)
    return checks["quality"]


def test_general_mitsubishi_is_not_evidence_for_either_division():
    title = "三菱 KFR-35GW/AIVBp"
    for extract in (crawl_jd.infer_brand, crawl_suning.parse_brand, crawl_zol.infer_brand):
        brand = merge_data.normalize_brand(extract(title))
        assert brand == "三菱"
        assert not validated(brand=brand)["unknown_brands"]
    for name in ("三菱电机", "三菱重工", "三菱"):
        assert merge_data.normalize_brand(name) == name
        assert not validated(brand=name)["unknown_brands"]
    assert merge_data.normalize_brand("Mitsubishi") == "三菱"


@pytest.mark.parametrize("title,expected", [
    ("日立KFR-72LW/BpGHA", "日立"),
    ("富士通将军ASQG12LMCA(KFR-35GW/Bpma)", "富士通将军"),
    ("CHEBLO KFRD-35GW/Y(YH)", "CHEBLO"),
])
def test_zol_cached_titles(title, expected):
    # Snapshot titles from crawl_state/zol/enriched.jsonl.
    brand = merge_data.normalize_brand(title.split(" ")[0])
    assert brand == expected
    assert validated(brand=brand)["brand_polluted"] == 0


@pytest.mark.parametrize("raw,expected", [("二级能效", "2级"), ("三级能效", "3级")])
def test_mall_card_grades_are_canonicalized_before_live_checks(raw, expected):
    card = crawl_midea.parse_card(f"小天鹅 KFR-35GW/N8HL1 变频 壁挂式 1.5匹 {raw}")
    assert card["energy_grade"] == raw
    row = merge_data.merge_group(merge_data.identity_of(card), [card])
    assert row["brand"] == "小天鹅" and row["energy_grade"] == expected
    assert not validated(brand=row["brand"], energy_grade=row["energy_grade"])["bad_energy_grade"]


@pytest.mark.parametrize("grade", ["1级", "新一级", "超一级", "2级", "3级", "4级", "5级"])
def test_grade_is_not_a_substitute_for_apf(grade):
    assert not validated(energy_grade=grade, hp=merge_data.normalize_hp("大1.0"))["bad_hp"]
    for apf in (None, 4.99):
        assert not merge_data.check_publication(
            {"ac_type": "壁挂式", "inverter": True, "energy_grade": grade, "apf": apf}
        )[0]


@pytest.mark.parametrize("invalid", [
    {"brand": "三菱KFR-35GW/AIVBp"}, {"brand": "三菱 KF-26GW/B22"},
    {"brand": "富士通将"}, {"brand": "未收录厂商"}, {"brand": "未知"},
    {"energy_grade": "三级能效"}, {"energy_grade": "6级"}, {"energy_grade": "未知"},
    {"hp": "大1.0"}, {"hp": "2匹起"}, {"hp": "1.5-3匹"},
])
def test_rejects_polluted_unknown_and_unprocessed_values(invalid):
    with pytest.raises(ValueError, match="invalid published values"):
        validated(**invalid)


@pytest.mark.parametrize("name", ["三菱", "三菱重工", "三菱电机", "富士通将军"])
def test_distinct_names_survive_source_extractors(name):
    for extract in (crawl_jd.infer_brand, crawl_suning.parse_brand, crawl_zol.infer_brand):
        assert extract(name + "KFR-35GW/ABC") == name


def test_quality_is_also_enforced_before_publication():
    from scripts.prepare_pages_payload import require_valid
    sample = {"model": "KFR-35GW/ABC", "brand": "三菱", "source": "JD",
              "apf": 5.4, "ac_type": "壁挂式", "inverter": True,
              "source_url": "https://item.jd.com/1234.html", "energy_grade": "二级能效"}
    item = merge_data.merge_group(merge_data.identity_of(sample), [sample])
    payload = {"items": [item], "count": 1}
    require_valid(payload)
    item["energy_grade"] = "6级"
    with pytest.raises(ValueError, match="invalid published values"):
        require_valid(payload)

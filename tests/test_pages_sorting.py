"""Node-vm tests for the Pages SPA multi-level sort (Excel style) and
numeric range filters.  Loads docs/app.js inside a mocked DOM and drives
the pure compareRows / applyFilters logic (same approach as crawl_phones'
test_cnmo_pages_regressions.py)."""

from __future__ import annotations

import json
import subprocess
import textwrap
from copy import deepcopy
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

SAMPLE_ITEMS = [
    {"identity_key": "kfr35gw/a1", "brand": "华凌", "model": "KFR-35GW/A1",
     "ac_type": "壁挂式", "inverter": True, "apf": 5.3, "air_flow": 730,
     "price": 1499, "cooling_capacity": 3500, "source_count": 2, "hp": "1匹",
     "energy_grade": "新一级",
     "throttle_type": "电子膨胀阀", "coil_rows": "双排", "indoor_noise": "18-35-41dB",
     "atomic_source_names": ["PConline", "JD"]},
    {"identity_key": "kfr35gw/a2", "brand": "华凌", "model": "KFR-35GW/A2",
     "ac_type": "壁挂式", "inverter": True, "apf": 5.3, "air_flow": 700,
     "price": 1299, "cooling_capacity": 3500, "source_count": 1, "hp": "2匹",
     "energy_grade": "1级",
     "throttle_type": "电子膨胀阀", "coil_rows": "1.6排", "indoor_noise": "20-38-42dB",
     "atomic_source_names": ["PConline"]},
    {"identity_key": "kfr35gw/a3", "brand": "华凌", "model": "KFR-35GW/A3",
     "ac_type": "壁挂式", "inverter": True, "apf": 5.0, "air_flow": 760,
     "price": 1199, "cooling_capacity": 3400, "source_count": 1, "hp": "大1匹",
     "energy_grade": "2级",
     "throttle_type": "毛细管", "coil_rows": "单排", "indoor_noise": "19-37-40dB",
     "atomic_source_names": ["PConline"]},
    {"identity_key": "kfr35gw/a4", "brand": "华凌", "model": "KFR-35GW/A4",
     "ac_type": "壁挂式", "inverter": True, "apf": None, "air_flow": None,
     "price": 999, "cooling_capacity": 3300, "source_count": 1, "hp": "3匹",
     "energy_grade": "3级",
     "throttle_type": "未知", "coil_rows": "未知", "indoor_noise": "",
     "atomic_source_names": ["PConline"]},
]



def sample_items():
    items = deepcopy(SAMPLE_ITEMS)
    for row in items:
        row["hardware_evidence"] = {
            key: {"model": row["model"], "value": row[key],
                  "url": "https://example.org/teardown", "checked_at": "2026-11-30"}
            for key in ("throttle_type", "coil_rows") if row[key] != "未知"
        }
    return items


def run_ui(script, items=None, config=None):
    """Exercise the real startup, controls and event handlers without network access."""
    node_code = textwrap.dedent(r"""
        const fs = require("fs");
        const vm = require("vm");
        const request = JSON.parse(fs.readFileSync(0, "utf8"));
        class Element {
          constructor(tagName) {
            this.tagName = tagName;
            this.children = [];
            this.value = "";
            this.dataset = {};
            this.className = "";
            this.style = {};
            this.listeners = {};
            this.textContent = "";
          }
          append(...children) { this.children.push(...children); }
          replaceChildren(...children) { this.children = children; }
          setAttribute(key, value) { this[key] = value; }
          addEventListener(event, fn) { this.listeners[event] = fn; }
          emit(event) { (this.listeners[event] || this["on"+event])({target:this}); }
          click() { if (!this.disabled) this.emit("click"); }
          input(value) { this.value=value; this.emit("input"); }
          showModal() { this.open = true; }
          scrollIntoView() {}
        }
        const elements = {};
        const markup = fs.readFileSync("docs/index.html", "utf8");
        for (const [,tag,id] of markup.matchAll(/<([a-z]+)[^>]* id="([^"]+)"/g)) {
          elements[id] = new Element(tag);
        }
        const document = {
          getElementById: (id) => elements[id] || null,
          createElement: (tag) => new Element(tag),
          querySelector: () => null
        };
        const files = {
          "data/latest.json": { items: request.items },
          "data/filter_conditions.json": request.config || JSON.parse(fs.readFileSync("config/filter_conditions.json"))
        };
        const fetch = async url => ({ok: !!files[url], json: async () => files[url]});
        const ctx = {document, fetch, console, URL, data: request.items};
        vm.createContext(ctx);
        vm.runInContext(fs.readFileSync("docs/app.js", "utf8"), ctx);
        setImmediate(() => {
          if (elements.error.textContent) throw new Error(elements.error.textContent);
          const helpers = `
            function listChips() {
              return ["filter-bar","common-bar"].flatMap(id => $(id).children).map(group => ({
                group: group.children[0].textContent,
                values: group.children[1].children.map(chip => ({
                  value: chip.textContent, active: chip.className.includes("active")
                }))
              }));
            }
            function chip(key, value) {
              return ["filter-bar","common-bar"].flatMap(id => $(id).children)
                .flatMap(g => g.children[1].children)
                .find(c => c.dataset.key === key && c.dataset.value === value);
            }
            function rangeInput(id) {
              return $("numeric-ranges").children.flatMap(g => g.children[1].children).find(c => c.id === id);
            }
            function ids() { return results.map(r => r.identity_key); }
            function count() { return $("result-count").dataset.matched; }
          `;
          const out = vm.runInContext(helpers + "(() => {" + request.script + "})()", ctx);
          process.stdout.write(JSON.stringify(out));
        });
    """)
    payload = {"items": sample_items() if items is None else items, "script": script, "config": config}
    proc = subprocess.run(["node", "-e", node_code], cwd=ROOT, input=json.dumps(payload),
                          capture_output=True, encoding="utf-8", timeout=30)
    assert proc.returncode == 0, proc.stderr[:1600]
    return json.loads(proc.stdout)


def run_app_js(sort_levels: list[dict], numeric_ranges: dict | None = None):
    ranges = "" if numeric_ranges is None else f"numericRanges = {json.dumps(numeric_ranges)};"
    return run_ui(f"""
        sortLevels = {json.dumps(sort_levels)};
        {ranges}
        return {{
          sorted: [...data].sort(compareRows).map(r => r.identity_key),
          filtered: applyFilters().map(r => r.identity_key),
          chips: listChips()
        }};
    """)


class TestMultiLevelSort:
    def test_second_level_price_breaks_apf_tie(self):
        # 第一关键字 APF 降序，第二关键字价格升序
        out = run_app_js([
            {"key": "apf", "dir": "desc"},
            {"key": "price", "dir": "asc"},
        ])
        assert out["sorted"] == ["kfr35gw/a1", "kfr35gw/a2", "kfr35gw/a3", "kfr35gw/a4"]
        # 但隐式多源优先：a1 是 2 源 → a1 在 a2 前（除非第一级是 source_count）
        assert out["sorted"][0] == "kfr35gw/a1"  # 多源隐式优先

    def test_explicit_apf_price_asc_with_multi_source_implicit(self):
        # 验证隐式多源：a1(2源) 在 apf 同级时排最前
        out = run_app_js([
            {"key": "apf", "dir": "desc"},
            {"key": "price", "dir": "desc"},
        ])
        assert out["sorted"][0] == "kfr35gw/a1"
        assert out["sorted"][1] == "kfr35gw/a2"  # apf 同 5.3，价格降序 → a1(1499) 先
        assert out["sorted"][2] == "kfr35gw/a3"  # apf 5.0
        assert out["sorted"][3] == "kfr35gw/a4"  # apf None 排最后

    def test_third_level_air_flow(self):
        # APF → 价格 → 风量 三级
        out = run_app_js([
            {"key": "apf", "dir": "desc"},
            {"key": "price", "dir": "asc"},
            {"key": "air_flow", "dir": "desc"},
        ])
        assert out["sorted"][-1] == "kfr35gw/a4"  # 空值排最后
        assert out["sorted"][0] == "kfr35gw/a1"   # 多源隐式优先

    def test_four_levels_supported(self):
        out = run_app_js([
            {"key": "apf", "dir": "desc"},
            {"key": "price", "dir": "asc"},
            {"key": "air_flow", "dir": "desc"},
            {"key": "cooling_capacity", "dir": "desc"},
        ])
        assert len(out["sorted"]) == 4

    def test_implicit_multi_source_first(self):
        # 无显式 source_count 级时，多源隐式优先（a1 2源排最前）
        out = run_app_js([{"key": "apf", "dir": "desc"}])
        assert out["sorted"][0] == "kfr35gw/a1"

    def test_explicit_source_count_first_respects_direction(self):
        # 显式 source_count 第一级升序 → 单源在前
        out = run_app_js([{"key": "source_count", "dir": "asc"}])
        assert out["sorted"][0] in ("kfr35gw/a2", "kfr35gw/a3", "kfr35gw/a4")
        assert out["sorted"][-1] == "kfr35gw/a1"  # 2源最后


class TestNumericRangeFilter:
    def test_apf_min_range(self):
        out = run_app_js([{"key": "apf", "dir": "desc"}],
                         numeric_ranges={"apf": {"min": "5.2"}})
        assert "kfr35gw/a1" in out["filtered"]
        assert "kfr35gw/a2" in out["filtered"]
        assert "kfr35gw/a3" not in out["filtered"]  # apf 5.0 < 5.2
        assert "kfr35gw/a4" not in out["filtered"]  # apf None 无值不满足

    def test_price_range(self):
        out = run_app_js([{"key": "price", "dir": "desc"}],
                         numeric_ranges={"price": {"min": "1200", "max": "1500"}})
        assert "kfr35gw/a1" in out["filtered"]   # 1499
        assert "kfr35gw/a2" in out["filtered"]   # 1299
        assert "kfr35gw/a3" not in out["filtered"]  # 1199 < 1200
        assert "kfr35gw/a4" not in out["filtered"]  # 999 < 1200

    def test_noise_max_range(self):
        out = run_app_js([{"key": "indoor_noise_max", "dir": "asc"}],
                         numeric_ranges={"indoor_noise_max": {"max": "41"}})
        assert "kfr35gw/a1" in out["filtered"]   # 41 ≤ 41
        assert "kfr35gw/a2" not in out["filtered"]  # 42 > 41
        assert "kfr35gw/a4" not in out["filtered"]  # 无噪音值


class TestFilterChips:
    def test_hp_chips_numeric_order(self):
        """匹数按数值排序，APF 未知的 3匹机型不产生选项。"""
        out = run_app_js([{"key": "apf", "dir": "desc"}])
        hp_group = next(g for g in out["chips"] if g["group"] == "匹数")
        values = [c["value"] for c in hp_group["values"]]
        assert values == ["1匹", "大1匹", "2匹"], f"实际: {values}"

    def test_energy_grade_chips_order(self):
        """能效等级：新一级最前，其余按数值。仅展示合格机型选项。"""
        out = run_app_js([{"key": "apf", "dir": "desc"}])
        eg_group = next(g for g in out["chips"] if g["group"] == "能效等级")
        values = [c["value"] for c in eg_group["values"]]
        assert values == ["新一级", "1级", "2级"], f"实际: {values}"

    def test_selected_chip_has_active_class(self):
        """默认选中 throttle_type=电子膨胀阀 → 对应 chip 有 active。"""
        out = run_app_js([{"key": "apf", "dir": "desc"}])
        tt_group = next(g for g in out["chips"] if g["group"] == "节流装置")
        by_value = {c["value"]: c["active"] for c in tt_group["values"]}
        assert by_value.get("电子膨胀阀") is True
        assert by_value.get("毛细管") is False

    def test_unselected_groups_have_no_active(self):
        """未筛选的组（铜管排数）无 active chip。"""
        out = run_app_js([{"key": "apf", "dir": "desc"}])
        coil_group = next(g for g in out["chips"] if g["group"] == "铜管排数")
        assert all(c["active"] is False for c in coil_group["values"])


def test_empty_ranges_and_clicking_last_chip_do_not_exclude_unknowns():
    items = sample_items()
    items[0].pop("price")
    items[1].pop("air_flow")
    assert run_ui("""
      const counts = [count()];
      chip("throttle_type", "电子膨胀阀").click();
      counts.push(count());
      rangeInput("price-max").input("1500");
      counts.push(count());
      rangeInput("price-max").input("");
      counts.push(count());
      filters.hp = new Set();
      numericRanges = {price:{min:""}, air_flow:{}};
      counts.push(applyFilters().length);
      return counts;
    """, items) == [2, 3, 2, 3, 3]


def test_default_preference_requires_verified_model_url_and_value():
    items = sample_items()[:3]
    items[0]["hardware_evidence"]["throttle_type"]["model"] += "A"
    items[1]["hardware_evidence"]["throttle_type"]["url"] = "javascript:alert(1)"
    items[2]["hardware_evidence"]["throttle_type"]["value"] = "电子膨胀阀"
    out = run_ui("""
      return [count(), rows.map(r=>r.throttle_type), rows.map(r=>r.proof),
              csvFor(rows).includes("javascript:")];
    """, items)
    assert out == [3, ["未知"] * 3, ["一项已核验"] * 3, False]


def test_hard_gates_survive_config_and_ui_resets():
    config = json.loads((ROOT / "config/filter_conditions.json").read_text(encoding="utf-8"))
    config["required_conditions"] = []
    config["apf_thresholds"]["壁挂式"]["minimum"] = 0
    config["apf_thresholds"]["立柜式"]["minimum"] = 0
    items = [dict(sample_items()[0], identity_key=str(i), **extra) for i, extra in enumerate([
        {"ac_type": "立柜式", "apf": 4.2}, {"ac_type": "立柜式", "apf": 4.5},
        {"hp": "3匹", "apf": 4.99}, {"inverter": False}, {"inverter": "true"},
        {"ac_type": "移动空调"}, {"apf": "5.2?"},
        {"conflicts": {"apf": [4.9, 5.3]}}, {"ac_type": "立柜式", "apf": 4.19},
        {"apf": 5}, {"apf": 5.3}, {"apf": None}, {"conflicts": {"brand": ["A", "B"]}},
    ])]
    out = run_ui("""
      $("clear-all").click();
      const all = ids();
      chip("efficiency","优选 APF").click();
      const preferred = ids();
      $("reset-all").click();
      return [all,preferred,ids()];
    """, items, config)
    assert out == [["0", "1", "9", "10"], ["1", "10"], ["0", "1", "9", "10"]]


def test_scoped_resets_search_and_selected_tags():
    out = run_ui("""
      const counts = [count()];
      chip("hp","1匹").click();
      chip("hp","2匹").click();
      chip("sources","JD").click();
      counts.push(count());
      $("clear-preferences").click();
      counts.push(count());
      $("global-search").input("华凌 kFr-35GW/a3");
      counts.push(count());
      $("restore-common").click();
      counts.push(count());
      $("restore-preferences").click();
      counts.push(count());
      $("active-filters").children[0].click();
      counts.push(count());
      $("clear-common").click();
      counts.push(count());
      $("clear-all").click();
      counts.push(count());
      return counts;
    """)
    assert out == [2, 1, 1, 0, 1, 0, 2, 2, 3]


def test_conflicts_unknown_and_evidence_details():
    items = sample_items()
    items[0].update({
        "conflicts": {"coil_rows": ["双排", "单排"]},
        "source_urls": ["javascript:bad", "https://example.org/sku"],
        "field_evidence": {
            "coil_rows": [{"model": items[0]["model"], "value": "单排", "url": "https://example.org/other"}],
            "price": [{"raw": "<img src=x>", "source": "JD", "url": "javascript:alert(1)"}]
        }
    })
    out = run_ui("""
      chip("review","有差异待核").click();
      chip("proof","一项已核验").click();
      $("table-body").children[0].children[0].children[0].click();
      function flatten(el){return [el, ...el.children.flatMap(flatten)]}
      const content = flatten($("evidence-body"));
      return [count(), results[0].coil_rows, $("evidence-dialog").open,
              content.filter(c=>c.href).map(c=>c.href),
              content.some(c => c.textContent.includes("<img src=x>"))];
    """, items)
    assert out[:3] == [1, "未知", True]
    assert "https://example.org/other" in out[3] and "https://example.org/sku" in out[3]
    assert all(url.startswith("https://") for url in out[3])
    assert out[4]


@pytest.mark.parametrize("direction", ["asc", "desc"])
def test_missing_values_sort_last_within_source_group(direction):
    items = sample_items()
    items[1].update({"coil_rows": "未知", "price": None})
    out = run_ui("""
      $("clear-all").click();
      return ["price", "coil_rows"].map(key=>{
        sortLevels = [{key,dir:"%s"}];
        renderTable();
        return ids().at(-1);
      });
    """ % direction, items)
    assert out == ["kfr35gw/a2"] * 2


def test_qualified_measurements_not_concatenated():
    out = run_ui("""
      return [levelValue({outdoor_noise:"38~52dB(A)"},"outdoor_noise"),
              levelValue({cooling_capacity:"3.5 kW"},"cooling_capacity"),
              levelValue({air_flow:"700m3/h"},"air_flow"),
              levelValue({price:"1000至3000"},"price")];
    """)
    assert out == [52, 3500, 700, None]


def test_csv_full_selection_and_current_sort_cross_pages():
    import csv
    import io
    items = [dict(sample_items()[0], identity_key=f"model-{i}", price=i+1,
                  brand=' =1+1,"测试"') for i in range(56)]
    out = run_ui("""
      $("table-head").children.find(t => t.dataset.key==="price").click();
      $("table-head").children.find(t => t.dataset.key==="price").click();
      rangeInput("price-min").input("3");
      const firstPage = $("table-body").children.length;
      $("next-page").click();
      return [firstPage, $("table-body").children.length, csvFor(rows), csvFor(results)];
    """, items)
    assert out[:2] == [50, 4]
    assert out[2].startswith("\ufeff")
    all_rows, selected = [list(csv.DictReader(io.StringIO(raw.lstrip("\ufeff")))) for raw in out[2:]]
    assert len(all_rows) == 56
    assert [r["型号标识"] for r in selected] == [f"model-{i}" for i in range(55, 1, -1)]
    assert selected[0]["品牌"] == "'" + items[0]["brand"].strip()
    assert selected[0]["铜管证据"] == "https://example.org/teardown"


def test_actual_configuration_controls_defaults_and_dynamic_columns():
    config = json.loads((ROOT / "config/filter_conditions.json").read_text(encoding="utf-8"))
    config["default_conditions"][0]["value"] = "毛细管"
    items = sample_items()
    items[2]["indoor_size"] = "800×300×200mm"
    assert run_ui("""
      const keys = () => $("table-head").children.map(c => c.dataset.key);
      const initial = keys();
      $("all-columns").click();
      const all = keys();
      $("default-columns").click();
      return [ids(), initial.includes("indoor_size"), all.includes("indoor_size"),
              keys().includes("indoor_size")];
    """, items=items, config=config) == [["kfr35gw/a3"], False, True, False]


def test_promoted_columns_are_temporary_and_empty_columns_use_all_pages():
    items = [dict(sample_items()[0], identity_key=str(i), coil_rows="未知",
                  throttle_type="未知") for i in range(53)]
    items[-1]["outdoor_noise"] = "49dB"
    items[-1]["area"] = "16-24m2"
    out = run_ui("""
      const keys = () => $("table-head").children.map(c => c.dataset.key);
      const box = key => $("column-options").children.map(c=>c.children[0]).find(c=>c.value===key);
      $("all-columns").click();
      const all = keys();
      for(const k of ["area","price"]){const control=box(k);control.checked=false;control.emit("change");}
      rangeInput("area-exact").input("20");
      rangeInput("price-max").input("1800");
      const filtered = keys();
      $("clear-common").click();
      return [all,filtered,keys()];
    """, items)
    assert "outdoor_noise" in out[0] and "indoor_size" not in out[0]
    assert out[1][:6] == ["title", "brand", "ac_type", "hp", "area", "price"]
    assert "price" not in out[2] and "area" not in out[2]
    assert all({"coil_rows", "throttle_type"}.issubset(keys) for keys in out)


def test_area_and_launch_year_only_match_explicit_bounds():
    items = [dict(sample_items()[0], identity_key=str(i), area=area, launch_date=date)
             for i, (area, date) in enumerate([
                 ("15-20m2", "2024"), ("20～30㎡", "2025-03"), ("18至24平方米", "2025-13"),
                 ("20", "2024"), ("约20㎡", "2024"), ("21-30平米", "2024"), (None, None)
             ])]
    assert run_ui("""
      rangeInput("area-exact").input("20");
      const suitable=ids();
      rangeInput("launch_year-min").input("2024");
      rangeInput("launch_year-max").input("2025");
      const both=ids();
      rangeInput("launch_year-max").input("2024");
      return [suitable,both,ids(),$("table-head").children[5].dataset.key];
    """,items) == [["0","1","2"],["0","1"],["0"],"area"]


def test_official_requires_field_reading_and_matching_domain():
    items = [dict(sample_items()[0], identity_key=str(i), atomic_source_names=["Gree"],
                  field_evidence={"apf":[{"source":source, "url":url, "value":value}]})
             for i, (source, url, value) in enumerate([
                 ("Gree", "https://www.gree.com.cn/ac", 5.3),
                 ("Leader", "https://leader.com.cn/ac", 5.3),
                 ("MideaMall", "https://mall.midea.cn/ac", 5.3),
                 ("Gree", "https://gree.com.cn.example.org/ac", 5.3),
                 ("Gree", "https://leader.com.cn/ac", 5.3),
                 ("Leader", "https://fakeleader.com.cn/ac", 5.3),
                 ("MideaMall", "https://mall.midea.cn/ac", None),
                 ("PConline", "https://gree.com.cn/ac", 5.3)
             ])]
    assert run_ui("""
      chip("official", "含官网核验").click();
      const selected=ids();
      chip("official", "无官网核验").click();
      return [selected,ids(),$("table-head").children[5].dataset.key];
    """, items) == [["0","1","2"],["3","4","5","6","7"],"official"]


def test_csv_and_dynamic_columns_keep_swing_and_extended_parameters():
    import csv
    import io
    item = dict(sample_items()[0], swing_mode="上下左右", color="白色", indoor_weight=10.5,
                cool_heat_type="冷暖型", conflicts={"swing_mode": ["上下", "上下左右"]})
    keys, data = run_ui("""
      $("all-columns").click();
      return [$("table-head").children.map(c => c.dataset.key), csvFor(rows)];
    """, [item])
    assert {"swing_mode", "color", "cool_heat_type", "indoor_weight"} <= set(keys)
    record = next(csv.DictReader(io.StringIO(data.lstrip("\ufeff"))))
    assert record["扫风方式"] == "上下左右" and record["机身颜色"] == "白色"
    assert record["内机重量（kg）"] == "10.5" and "swing_mode" in record["待核字段"]

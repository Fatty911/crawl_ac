"use strict";

const DATA_URL = "data/latest.json";
const CONFIG_URL = "data/filter_conditions.json";
const PAGE_SIZE = 50;
const MAX_SORT_LEVELS = 4;
const HARDWARE = ["throttle_type", "coil_rows"];
const PINNED = ["title", "brand", "ac_type", "hp"];
const OFFICIAL = {Gree: "gree.com.cn", Leader: "leader.com.cn", MideaMall: "midea.cn"};
const HARD_GATES = ["ac_type", "inverter", "apf"];
const UNKNOWN = "未知";
const $ = id => document.getElementById(id);
const collator = new Intl.Collator("zh-CN", {numeric: true});
let config, labels, columnKeys, visible, rows = [], results = [], page = 1;
let filters = {}, numericRanges = {}, search = "", preferSources = true;
let sortLevels = [{key: "source_count", dir: "desc"}];

function node(tag, text, cls) {
  const el = document.createElement(tag);
  if (text != null) el.textContent = text;
  if (cls) el.className = cls;
  return el;
}

function button(text, action, cls, label) {
  const el = node("button", text, cls);
  if (label) el.setAttribute("aria-label", label);
  el.addEventListener("click", action);
  return el;
}

function safeLink(raw) {
  if (typeof raw !== "string" || !/^https?:\/\/[^/\s]/i.test(raw) || /[\s\\<>"'\u0000-\u001f]/.test(raw)) return "";
  try {
    const url = new URL(raw);
    if (url.username || url.password || !url.hostname.includes(".") || url.pathname === "/" ||
        (url.port && !["80", "443"].includes(url.port)) ||
        /(^|\.)(localhost|local)\.?$|^\d+\.\d+\.\d+\.\d+$/i.test(url.hostname)) return "";
    return url.href;
  } catch { return ""; }
}

function addLink(parent, value, text) {
  const href = safeLink(value);
  if (!href) return;
  const anchor = node("a", text || new URL(href).hostname + " ↗");
  Object.assign(anchor, {href, target: "_blank", rel: "noopener noreferrer"});
  parent.append(anchor);
}

function textOf(value) {
  if (typeof value === "number" && Number.isFinite(value)) return String(value);
  return typeof value === "string" && value.trim() ? value.trim() : UNKNOWN;
}

function decimal(raw) {
  const text = textOf(raw);
  return /^\d+(?:\.\d+)?$/.test(text) && Number.isFinite(Number(text)) ? Number(text) : null;
}

// Configuration can add restrictions, but neither it nor user actions can lower the floors.
function admitted(item) {
  if (!item || item.inverter !== true || !["壁挂式", "立柜式"].includes(item.ac_type)) return false;
  if ([...HARD_GATES, "brand", "model"].some(k => Object.hasOwn(item.conflicts || {}, k))) return false;
  const apf = decimal(item.apf);
  const floor = item.ac_type === "壁挂式" ? 5 : 4.2;
  return apf !== null && apf >= Math.max(floor, config.apf_thresholds[item.ac_type].minimum) &&
    config.required_conditions.every(({key, value}) =>
      Array.isArray(value) ? value.includes(item[key]) : value === item[key]);
}

function preferred(item) {
  const threshold = item.ac_type === "壁挂式" ? 5.3 : 4.5;
  return decimal(item.apf) >= Math.max(threshold, config.apf_thresholds[item.ac_type].preferred);
}

function modelKey(value) {
  return typeof value === "string" ? value.normalize("NFKC").toLowerCase().replace(/\s/g, "")
    .replace(/^(kfr?d?)-/, "$1") : "";
}

function verifiedHardware(item, key) {
  const fact = item.hardware_evidence?.[key];
  if (!fact || !safeLink(fact.url) || fact.value !== item[key] || Object.hasOwn(item.conflicts || {}, key)) return null;
  const model = modelKey(fact.model);
  if (!model || ![item.model, item.identity_key].some(v => modelKey(v) === model)) return null;
  const valid = key === "throttle_type" ? ["电子膨胀阀", "毛细管"].includes(fact.value)
    : ["单排", "1.6排", "双排"].includes(fact.value);
  return valid ? fact : null;
}

function officialReading(fact) {
  if (!fact || !Object.hasOwn(OFFICIAL, fact.source) || !safeLink(fact.url) ||
      fact.value == null || ["", UNKNOWN].includes(String(fact.value).trim())) return false;
  const domain = OFFICIAL[fact.source], host = new URL(fact.url).hostname;
  return host === domain || host.endsWith("." + domain);
}

function prepareRow(item) {
  const row = {...item, hardware_evidence: {}};
  for (const key of HARDWARE) {
    const fact = verifiedHardware(item, key);
    row[key] = fact?.value || UNKNOWN;
    if (fact) row.hardware_evidence[key] = fact;
  }
  row.sources = [...new Set((item.atomic_source_names || []).map(textOf).filter(s => s !== UNKNOWN))];
  row.source_count = row.sources.length;
  row.source_urls = [...new Set((item.source_urls || []).map(safeLink).filter(Boolean))];
  row.title = textOf(item.model || item.title || item.identity_key);
  row.proof = ["暂无证据", "一项已核验", "两项已核验"][Object.keys(row.hardware_evidence).length];
  row.review = Object.values(row.conflicts || {}).some(v => v?.length) ? "有差异待核" : "无待核差异";
  row.official = Object.values(item.field_evidence || {}).some(facts =>
    Array.isArray(facts) && facts.some(officialReading)) ? "含官网核验" : "无官网核验";
  row.efficiency = preferred(row) ? "优选 APF" : "达标";
  row.search = [item.identity_key, item.title, ...columnKeys.map(k => display(row, k))]
    .join(" ").normalize("NFKC").toLowerCase();
  return row;
}

function display(item, key) {
  if (key === "sources") return item.sources.join("、") || UNKNOWN;
  if (key === "inverter") return item.inverter === true ? "变频" : UNKNOWN;
  return textOf(item[key]);
}

// Match the rated quantity and unit. Do not concatenate ranges, capacity and power.
function levelValue(item, key) {
  if (key === "launch_year") {
    const year = textOf(item.launch_date).match(/^(\d{4})(?:-(?:0[1-9]|1[0-2]))?$/);
    return year ? Number(year[1]) : null;
  }
  if (key === "indoor_noise_max" || key === "outdoor_noise") {
    const field = key === "indoor_noise_max" ? "indoor_noise" : key;
    const raw = textOf(item[field] || item[field + "_raw"]).normalize("NFKC");
    const parts = raw.replace(/dB(?:\(A\))?/gi, "").split(/[-~至、/—–]/).map(decimal);
    return parts.includes(null) ? null : Math.max(...parts);
  }
  const value = textOf(item[key]);
  if (value === UNKNOWN) return null;
  if (key === "hp") {
    const match = value.match(/^([大小]?)(\d+(?:\.\d+)?)匹$/);
    return match ? +match[2] + (match[1] === "大" ? 0.1 : match[1] === "小" ? -0.1 : 0) : null;
  }
  if (key === "energy_grade") return value === "新一级" ? 0 : decimal(value.replace(/级$/, ""));
  if (key === "coil_rows") return value === "双排" ? 2 : value === "单排" ? 1 : decimal(value.replace(/排$/, ""));
  if (key === "throttle_type") return value === "电子膨胀阀" ? 2 : value === "毛细管" ? 1 : null;
  if (key === "launch_date") return /^\d{4}(-\d{2})?$/.test(value) ? value : null;
  if (["brand", "ac_type", "title", "refrigerant"].includes(key)) return value;
  if (key === "price") return decimal(value.replace(/^[¥￥]\s*/, "").replace(/元$/, ""));
  if (key === "air_flow") return decimal(value.replace(/m[³3]\/h$/i, ""));
  if (/_(power|capacity)$/.test(key)) {
    const match = value.match(/^(\d+(?:\.\d+)?)\s*(k?W)?$/i);
    return match ? +match[1] * (/kw/i.test(match[2]) ? 1000 : 1) : null;
  }
  return decimal(value);
}

function compareLevel(a, b, key, dir) {
  const x = levelValue(a, key), y = levelValue(b, key);
  if (x === null || y === null) return Number(x === null) - Number(y === null);
  const diff = typeof x === "number" ? x - y : collator.compare(x, y);
  return dir === "desc" ? -diff : diff;
}

function compareRows(a, b) {
  if (preferSources && sortLevels[0]?.key !== "source_count") {
    const diff = compareLevel(a, b, "source_count", "desc");
    if (diff) return diff;
  }
  for (const {key, dir} of sortLevels) {
    const diff = compareLevel(a, b, key, dir);
    if (diff) return diff;
  }
  return collator.compare(a.identity_key, b.identity_key);
}

function valuesFor(item, key) {
  return key === "sources" ? item.sources : [display(item, key)];
}

function isSet(value) {
  return value != null && value !== "";
}

function activeRanges() {
  return Object.entries(numericRanges).filter(([, r]) => isSet(r.min) || isSet(r.max) || isSet(r.exact));
}

function fitsRoom(area, size) {
  const match = textOf(area).normalize("NFKC").replace(/\s/g, "")
    .match(/^(\d+(?:\.\d+)?)(?:m2|平方米|平米)?[-~至–—](\d+(?:\.\d+)?)(?:m2|平方米|平米)$/i);
  return !!match && Number(match[1]) > 0 && Number(match[1]) <= size && size <= Number(match[2]);
}

function applyFilters() {
  const words = search.normalize("NFKC").toLowerCase().split(/\s+/).filter(Boolean);
  const ranges = activeRanges();
  return rows.filter(item =>
    words.every(word => item.search.includes(word)) &&
    Object.entries(filters).every(([key, chosen]) =>
      !chosen.size || valuesFor(item, key).some(v => chosen.has(v))) &&
    ranges.every(([key, range]) => {
      if (key === "area") return fitsRoom(item.area, Number(range.exact));
      const value = levelValue(item, key);
      return value !== null && (!isSet(range.min) || value >= Number(range.min)) &&
        (!isSet(range.max) || value <= Number(range.max));
    }));
}

function options(group) {
  if (group.options) return group.options;
  const values = [...new Set(rows.flatMap(r => valuesFor(r, group.key)))];
  if (values.length === 1 && values[0] === UNKNOWN && !HARDWARE.includes(group.key)) return [];
  return values.sort((a, b) => {
    if (a === UNKNOWN || b === UNKNOWN) return Number(a === UNKNOWN) - Number(b === UNKNOWN);
    const key = group.key;
    const dir = HARDWARE.includes(key) ? "desc" : "asc";
    return compareLevel({[key]: a}, {[key]: b}, key, dir) || collator.compare(a, b);
  });
}

function renderFilters() {
  $("filter-bar").replaceChildren();
  $("common-bar").replaceChildren();
  for (const group of config.filter_groups) {
    const choices = options(group);
    if (!choices.length) continue;
    const {key, label} = group;
    const box = node("div", null, "filter-group");
    const chips = node("div", null, "options");
    for (const value of choices) {
      const active = !!filters[key]?.has(value);
      const chip = button(value, () => {
        const selected = filters[key] || new Set();
        if (selected.has(value)) selected.delete(value);
        else {
          if (!group.multi) selected.clear();
          selected.add(value);
        }
        if (selected.size) filters[key] = selected;
        else delete filters[key];
        for (const sibling of chips.children) {
          const on = selected.has(sibling.dataset.value);
          sibling.className = on ? "chip active" : "chip";
          sibling.setAttribute("aria-pressed", String(on));
        }
        renderTable();
      }, active ? "chip active" : "chip");
      Object.assign(chip.dataset, {key, value});
      chip.setAttribute("aria-pressed", String(active));
      chips.append(chip);
    }
    box.append(node("strong", label), chips);
    $(group.scope === "preference" ? "filter-bar" : "common-bar").append(box);
  }
}

function renderNumericRanges() {
  const panel = $("numeric-ranges");
  panel.replaceChildren();
  for (const range of config.ranges) {
    const {key, label} = range;
    const group = node("div", null, "range-group");
    const inputs = node("div", null, "options");
    for (const bound of ["min", "max", "exact"]) {
      if (!range[bound]) continue;
      const input = node("input");
      const placeholder = bound === "exact" ? "实际面积" : bound === "min" ? "最小值" : "最大值";
      Object.assign(input, {type: "number", step: "any", min: "0", placeholder,
        id: key + "-" + bound, value: numericRanges[key]?.[bound] ?? ""});
      input.setAttribute("aria-label", label + placeholder);
      input.addEventListener("input", () => {
        const next = {...numericRanges[key], [bound]: input.value};
        if (isSet(next.min) || isSet(next.max) || isSet(next.exact)) numericRanges[key] = next;
        else delete numericRanges[key];
        renderTable();
      });
      inputs.append(input);
    }
    inputs.append(button("×", () => {
      delete numericRanges[key];
      renderNumericRanges();
      renderTable();
    }, "remove", "清除" + label));
    group.append(node("strong", label), inputs);
    panel.append(group);
  }
}

function resetScope(scope, defaults) {
  const groups = config.filter_groups.filter(g => !scope || (g.scope || "common") === scope);
  for (const group of groups) {
    delete filters[group.key];
    if (defaults) {
      const pref = config.default_conditions.find(c => c.key === group.key);
      if (pref && rows.some(r => valuesFor(r, group.key).includes(pref.value))) {
        filters[group.key] = new Set([pref.value]);
      }
    }
  }
  if (!scope || scope === "common") numericRanges = {};
  if (!scope) search = $("global-search").value = "";
  renderFilters();
  renderNumericRanges();
  renderTable();
}

function renderActive() {
  const bar = $("active-filters");
  bar.replaceChildren();
  let common = 0;
  function active(text, clear) {
    bar.append(button(text + " ×", () => { clear(); renderTable(); }, "tag", "取消" + text));
  }
  if (search.trim()) active(search.trim(), () => { search = $("global-search").value = ""; });
  for (const group of config.filter_groups) {
    for (const value of filters[group.key] || []) {
      if (group.scope !== "preference") common++;
      active(group.label + " " + value, () => {
        filters[group.key].delete(value);
        if (!filters[group.key].size) delete filters[group.key];
        renderFilters();
      });
    }
  }
  for (const [key, {min, max, exact}] of activeRanges()) {
    common++;
    const label = config.ranges.find(r => r.key === key).label;
    const bounds = isSet(exact) ? " " + exact : (isSet(min) ? " ≥ " + min : "") + (isSet(max) ? " ≤ " + max : "");
    active(label + bounds, () => {
      delete numericRanges[key];
      renderNumericRanges();
    });
  }
  if (!bar.children.length) bar.append(node("span", "全部合格机型", "hint"));
  $("common-count").textContent = common ? "已选 " + common : "";
}

function select(options, value, label, update) {
  const sel = node("select");
  sel.setAttribute("aria-label", label);
  for (const option of options) {
    const el = node("option", option.label);
    el.value = option.key;
    sel.append(el);
  }
  sel.value = value;
  sel.addEventListener("change", () => { update(sel.value); renderSortLevels(); renderTable(); });
  return sel;
}

function renderSortLevels() {
  const list = $("sort-levels");
  list.replaceChildren();
  sortLevels.forEach((level, i) => {
    const label = "第 " + (i + 1) + " 关键字";
    const line = node("div", null, "sort-level");
    const fields = config.sort_fields.filter(f => !sortLevels.some(l => l !== level && l.key === f.key));
    const dirs = [{key: "asc", label: "升序"}, {key: "desc", label: "降序"}];
    line.append(node("b", i + 1),
      select(fields, level.key, label, v => { level.key = v; }),
      select(dirs, level.dir, label + "方向", v => { level.dir = v; }),
      button("×", () => { sortLevels.splice(i, 1); renderSortLevels(); renderTable(); }, "remove", "移除" + label));
    list.append(line);
  });
  $("add-sort-level").hidden = sortLevels.length >= MAX_SORT_LEVELS;
}

function selectedColumns() {
  const aliases = {indoor_noise_max: "indoor_noise", efficiency: "apf", launch_year: "launch_date"};
  const active = [...Object.keys(filters).filter(k => filters[k].size), ...activeRanges().map(([key]) => key)];
  const promoted = active.map(key => aliases[key] || key);
  const fixed = new Set([...PINNED, ...promoted, ...HARDWARE]);
  const order = [...new Set([...PINNED, ...promoted, ...columnKeys, ...HARDWARE])];
  const shown = order.filter(key => fixed.has(key) || (visible.has(key) &&
    (!results.length || results.some(row => display(row, key) !== UNKNOWN))));
  return {fixed, shown};
}

function renderColumns(fixed, shown) {
  const panel = $("column-options");
  panel.replaceChildren();
  for (const key of columnKeys) {
    const label = node("label", null, "check");
    const box = node("input");
    Object.assign(box, {type: "checkbox", value: key, checked: shown.includes(key),
      disabled: fixed.has(key) || (visible.has(key) && !shown.includes(key))});
    box.addEventListener("change", () => {
      if (box.checked) visible.add(key);
      else visible.delete(key);
      renderTable(page);
    });
    label.append(box, node("span", labels[key]));
    panel.append(label);
  }
}

function sortBy(key) {
  const dir = sortLevels[0]?.key === key ? (sortLevels[0].dir === "asc" ? "desc" : "asc") : "asc";
  sortLevels = [{key, dir}];
  renderSortLevels();
  renderTable();
}

function tableHead(keys) {
  const head = $("table-head");
  head.replaceChildren();
  for (const key of keys) {
    const sortKey = key === "indoor_noise" ? "indoor_noise_max" : key;
    const td = node("th");
    td.dataset.key = key;
    td.scope = "col";
    if (config.sort_fields.some(field => field.key === sortKey)) {
      const level = sortLevels.find(l => l.key === sortKey);
      const suffix = level ? (level.dir === "asc" ? " ↑" : " ↓") : "";
      const control = node("button", labels[key] + suffix);
      td.append(control);
      if (level === sortLevels[0] && level) td.setAttribute("aria-sort", level.dir === "asc" ? "ascending" : "descending");
      td.addEventListener("click", () => sortBy(sortKey));
    } else td.textContent = labels[key];
    head.append(td);
  }
}

function evidence(item) {
  $("evidence-title").textContent = display(item, "brand") + " · " + item.title;
  const body = $("evidence-body");
  body.replaceChildren();
  const urls = node("div", null, "links");
  item.source_urls.forEach(url => addLink(urls, url));
  body.append(node("p", "独立来源 " + item.source_count + " · " + display(item, "sources")), urls);
  const keys = new Set([...HARD_GATES, ...HARDWARE, ...Object.keys(item.conflicts || {}),
    ...Object.keys(item.field_evidence || {})]);
  for (const key of keys) {
    const box = node("section");
    const label = Object.hasOwn(labels, key) ? labels[key] : key;
    const different = item.conflicts?.[key];
    const hardware = HARDWARE.includes(key);
    box.append(node("h3", label + "　" + display(item, key)));
    if (different?.length) box.append(node("p", "来源差异待核 · " + different.map(textOf).join(" / "), "warn"));
    const fact = item.hardware_evidence[key];
    let facts = item.field_evidence?.[key] || [];
    if (hardware) {
      facts = facts.filter(f => safeLink(f.url) &&
        [item.model, item.identity_key].some(v => modelKey(v) && modelKey(v) === modelKey(f.model)));
      if (fact && !facts.some(f => f.url === fact.url && f.value === fact.value)) facts = [fact, ...facts];
    }
    if (!facts?.length) box.append(node("p", "暂无可核验的分项证据", "hint"));
    else for (const entry of facts) {
      const line = node("p");
      const info = [entry.source, entry.model, entry.raw ?? entry.value, entry.checked_at]
        .filter(isSet).map(String);
      line.textContent = (officialReading(entry) ? "官网核验 · " : "") + info.join(" · ");
      addLink(line, entry.url, " 查看原文 ↗");
      box.append(line);
    }
    body.append(box);
  }
  $("evidence-dialog").showModal();
}

function cell(item, key) {
  const td = node("td");
  td.dataset.key = key;
  const value = display(item, key);
  if (key === "title" || key === "review") {
    td.append(button(value, () => evidence(item), key === "review" && item.review === "有差异待核" ? "link warn" : "link"));
  } else if (key === "sources") {
    for (const source of item.sources) td.append(node("span", source, "source-tag"));
  } else {
    td.textContent = value;
    if (value === UNKNOWN) td.className = "unknown";
    if (item.conflicts?.[key]?.length) td.append(button("待核", () => evidence(item), "warn badge"));
    else if (key === "apf" && preferred(item)) td.append(node("span", "优选", "badge"));
    else if (item.hardware_evidence[key]) addLink(td, item.hardware_evidence[key].url, " ↗");
  }
  return td;
}

function renderTable(nextPage = 1) {
  page = nextPage;
  results = applyFilters().sort(compareRows);
  const {fixed, shown: keys} = selectedColumns();
  renderColumns(fixed, keys);
  renderActive();
  tableHead(keys);
  const body = $("table-body");
  body.replaceChildren();
  const offset = (page - 1) * PAGE_SIZE;
  for (const item of results.slice(offset, offset + PAGE_SIZE)) {
    const tr = node("tr");
    tr.dataset.identity = item.identity_key;
    for (const key of keys) tr.append(cell(item, key));
    body.append(tr);
  }
  if (!results.length) {
    const td = node("td", "暂无匹配机型，试试减少筛选条件。", "empty");
    td.colSpan = keys.length;
    const tr = node("tr");
    tr.append(td);
    body.append(tr);
  }
  const count = $("result-count");
  count.textContent = results.length + " / " + rows.length + " 款";
  Object.assign(count.dataset, {matched: results.length, total: rows.length});
  $("page-status").textContent = "第 " + page + " / " + Math.max(1, Math.ceil(results.length / PAGE_SIZE)) + " 页";
  $("prev-page").disabled = page <= 1;
  $("next-page").disabled = page * PAGE_SIZE >= results.length;
  $("export-all").disabled = !rows.length;
  $("export-current").disabled = !results.length;
  syncHeader(true);
}

// Keep natural page scrolling while fixing the header and bottom scrollbar to the viewport.
function syncHeader(rebuild = false) {
  const wrap = document.querySelector(".table-wrap");
  if (!wrap) return;
  const sticky = $("sticky-header"), table = $("data-table"), head = $("table-head");
  if (rebuild) {
    const clone = node("table");
    const copy = head.parentNode.cloneNode(true);
    copy.firstElementChild.removeAttribute("id");
    [...copy.querySelectorAll("th")].forEach((th, i) => {
      th.style.width = head.children[i].getBoundingClientRect().width + "px";
      th.querySelector("button")?.setAttribute("tabindex", "-1");
      th.addEventListener("click", () => head.children[i].click());
    });
    clone.append(copy);
    clone.style.width = table.offsetWidth + "px";
    sticky.replaceChildren(clone);
    $("table-scrollbar").firstElementChild.style.width = table.scrollWidth + "px";
  }
  const rect = wrap.getBoundingClientRect();
  sticky.hidden = rect.top >= 0 || rect.bottom <= head.offsetHeight;
  sticky.style.width = wrap.clientWidth + "px";
  sticky.style.left = rect.left + "px";
  sticky.scrollLeft = $("table-scrollbar").scrollLeft = wrap.scrollLeft;
}

function csvCell(value) {
  let text = String(value ?? "");
  if (/^\s*[=+@\-＝＋＠－]/u.test(text) || /^[\t\r\n]/.test(text)) text = "'" + text;
  return '"' + text.replace(/"/g, '""') + '"';
}

function csvFor(items) {
  const header = [...columnKeys.map(k => labels[k]), "型号标识", "来源链接", "节流证据", "铜管证据", "待核字段"];
  const records = items.map(item => [...columnKeys.map(key => display(item, key)), item.identity_key,
    item.source_urls.join(" | "), ...HARDWARE.map(k => safeLink(item.hardware_evidence[k]?.url)),
    Object.keys(item.conflicts || {}).filter(k => item.conflicts[k]?.length).join(" | ")]);
  return "\ufeff" + [header, ...records].map(row => row.map(csvCell).join(",")).join("\r\n");
}

function exportRows(items, name) {
  const href = URL.createObjectURL(new Blob([csvFor(items)], {type: "text/csv;charset=utf-8"}));
  const link = node("a");
  Object.assign(link, {href, download: "空调-" + name + ".csv"});
  link.click();
  setTimeout(() => URL.revokeObjectURL(href), 1000);
}

function bind() {
  $("global-search").addEventListener("input", e => { search = e.target.value; renderTable(); });
  $("clear-preferences").onclick = () => resetScope("preference", false);
  $("restore-preferences").onclick = () => resetScope("preference", true);
  $("clear-common").onclick = () => resetScope("common", false);
  $("restore-common").onclick = () => resetScope("common", true);
  $("clear-all").onclick = () => resetScope(null, false);
  $("reset-all").onclick = () => resetScope(null, true);
  $("prefer-sources").onchange = e => { preferSources = e.target.checked; renderTable(); };
  $("add-sort-level").onclick = () => {
    const field = config.sort_fields.find(f => !sortLevels.some(l => l.key === f.key));
    if (field && sortLevels.length < MAX_SORT_LEVELS) sortLevels.push({key: field.key, dir: "desc"});
    renderSortLevels();
    renderTable();
  };
  $("default-columns").onclick = () => { visible = new Set(config.columns); renderTable(page); };
  $("all-columns").onclick = () => { visible = new Set(columnKeys); renderTable(page); };
  $("prev-page").onclick = () => { renderTable(page - 1); $("result-count").scrollIntoView(); };
  $("next-page").onclick = () => { renderTable(page + 1); $("result-count").scrollIntoView(); };
  $("export-all").onclick = () => exportRows(rows, "合格全集");
  $("export-current").onclick = () => exportRows(results, "当前结果");
  const wrap = document.querySelector(".table-wrap");
  if (wrap) {
    window.addEventListener("resize", () => syncHeader(true));
    window.addEventListener("scroll", () => syncHeader(), {passive: true});
    wrap.addEventListener("scroll", () => syncHeader(), {passive: true});
    $("table-scrollbar").onscroll = e => { wrap.scrollLeft = e.target.scrollLeft; };
  }
}

async function loadJson(url) {
  const response = await fetch(url, {cache: "no-cache"});
  if (!response.ok) throw new Error(url + " HTTP " + response.status);
  return response.json();
}

async function start() {
  const [data, settings] = await Promise.all([loadJson(DATA_URL), loadJson(CONFIG_URL)]);
  config = settings;
  labels = {...Object.fromEntries(config.sort_fields.map(f => [f.key, f.label])), ...config.extra_columns};
  columnKeys = [...new Set([...config.columns, ...Object.keys(labels)])].filter(k => k !== "indoor_noise_max");
  visible = new Set(config.columns);
  rows = data.items.filter(admitted).map(prepareRow);
  const omitted = data.items.length - rows.length;
  const stamp = new Date(data.generated_at);
  $("updated").textContent = (Number.isFinite(stamp.getTime()) ? stamp.toLocaleDateString("zh-CN") + " 更新 · " : "") +
    rows.length + " 款合格机型" + (omitted ? " · 已隐藏 " + omitted + " 款未通过准入的机型" : "");
  bind();
  renderSortLevels();
  resetScope(null, true);
}

start().catch(error => {
  $("updated").textContent = "数据加载失败";
  $("result-count").textContent = "暂时无法显示机型";
  $("error").hidden = false;
  $("error").textContent = "请刷新重试。加载详情：" + error.message;
});

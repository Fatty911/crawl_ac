from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
from types import SimpleNamespace

import pytest
import requests
import yaml

from scripts import aws_pipeline as aws, aws_raw as raw, aws_collect as collect
from scripts import node_rotator

ROOT = Path(__file__).resolve().parents[1]
HEAD = "a" * 40
BASE = "cnb-data-example"


@pytest.mark.parametrize("day,hour,minute,result", [
    (3, 1, 30, "regular"), (18, 1, 59, "regular"), (5, 1, 30, "gaps"),
    (5, 1, 29, None), (3, 2, 0, None), (18, 18, 0, None), (4, 12, 0, None),
])
def test_daytime_in_beijing(day, hour, minute, result):
    t = datetime(2026, 9, day, hour, minute, tzinfo=timezone.utc)
    assert collect.schedule(t, "auto") == result
    if hour in (12, 18):
        with pytest.raises(ValueError):
            collect.schedule(t, "gaps")


def test_only_aws_collects_and_dispatch_is_not_scheduled():
    triggers = yaml.safe_load((ROOT / ".cnb.yml").read_text(encoding="utf8"))["main"]
    assert not any(k.startswith("crontab") for k in triggers)
    consumer = str(triggers["api_trigger"])
    assert "scripts.aws_raw consume" in consumer and "aws_raw check-publish" in consumer
    assert "cnb-data-aws-$AC_RAW_SHA256" in consumer
    for key in ("collect_sources", "git add -f", "HEAD:main", "crawl_jd.py", "AC_MODE", "AC_HARDWARE_ENRICH"):
        assert key not in consumer
    timer = (ROOT / "deploy/crawl-ac-aws.timer").read_text()
    assert "09:30:00 Asia/Shanghai" in timer and "Persistent=false" in timer
    assert "crawl-ac-aws@auto.service" in timer
    assert "PROXY" not in (ROOT / "deploy/crawl-ac-aws@.service").read_text()


def test_aws_requires_own_selector_and_loopback_proxy(monkeypatch):
    monkeypatch.setenv("AC_AWS_COLLECTOR", "1")
    monkeypatch.setenv("PROXY_ENABLED", "true")
    for key in ("HTTP_PROXY", "HTTPS_PROXY"):
        monkeypatch.setenv(key, aws.PROXY)
    monkeypatch.setattr(node_rotator, "CONTROLLER", "http://127.0.0.1:49090")
    assert node_rotator.required_proxy() == aws.PROXY
    monkeypatch.setenv("HTTP_PROXY", "http://localhost:7890")
    with pytest.raises(RuntimeError):
        node_rotator.required_proxy()


def payload(count=50, source="JD"):
    return json.dumps(dict(source="JD", items=[dict(source=source)] * count)).encode()


@pytest.mark.parametrize("name,data", [("jd.json", payload(49)), ("jd.json", payload(source="ZOL")),
                                        ("../jd.json", payload()), ("progress.json", payload())])
def test_reject_invalid_artifact(name, data):
    with pytest.raises(ValueError):
        raw.source_info(name, data)


@pytest.fixture
def batch(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    folder = tmp_path / "sources"
    root = tmp_path / "handoff"
    folder.mkdir()
    root.mkdir()
    (folder / "completed.json").write_text('["jd.json"]')
    (folder / "jd.json").write_bytes(payload())
    index, digest = aws.pack(folder, root, "gaps", HEAD, BASE)
    entries = [dict(name=p.name, state="uploaded", size=p.stat().st_size,
                    digest="sha256:" + raw.sha(p.read_bytes())) for p in root.iterdir()]
    release = dict(id=23, draft=True, prerelease=True, target_commitish=HEAD,
                   tag_name="aws-ac-" + digest, assets=entries)
    api = SimpleNamespace(request=lambda method, path: release if path == "/releases/23"
                          else {"object": {"sha": HEAD}}, get_release=lambda tag: None)
    def download(api, release, names, dest):
        for name in names:
            shutil.copyfile(root / name, dest / name)
    monkeypatch.setattr(raw, "download_assets", download)
    return api, index, digest, release, root


@pytest.mark.parametrize("fault", ["valid", "commit", "digest", "baseline", "missing", "extra",
                                    "repeated", "content", "stale", "published", "tag", "future"])
def test_verify_before_processing(batch, monkeypatch, fault):
    api, index, digest, release, root = batch
    assets = release["assets"]
    now = index["finished"]
    baseline = BASE
    calls = []
    monkeypatch.setattr(raw.collect_sources, "process", lambda paths, gap, finished: calls.append((paths, gap, finished)))
    if fault == "commit":
        release["target_commitish"] = "b" * 40
    if fault == "digest":
        assets[0]["digest"] = "sha256:" + "1" * 64
    if fault == "baseline":
        baseline += "-new"
    if fault == "missing":
        assets.remove(next(a for a in assets if a["name"] == "jd.json"))
    if fault == "extra":
        assets.append(dict(assets[0], name="progress.json"))
    if fault == "repeated":
        assets.append(assets[0])
    if fault == "content":
        (root / "jd.json").write_bytes(payload(51))
    if fault == "stale":
        now += 86400
    if fault == "future":
        now -= 90
    if fault == "tag":
        release["tag_name"] += "x"
    if fault == "published":
        release["draft"] = False
    if fault != "valid":
        with pytest.raises(ValueError):
            raw.consume(api, "23", digest, HEAD, baseline, now)
        assert not calls
    else:
        raw.consume(api, "23", digest, HEAD, baseline, now)
        assert len(calls) == 1 and calls[0][1] and calls[0][0][0].name == "jd.json"


@pytest.mark.parametrize("outcome", ["accepted", "rejected", "lost"])
def test_dispatch_binds_exact_batch_and_never_blindly_retries(monkeypatch, outcome):
    journal, posts = [], []
    record = dict(commit=HEAD, digest="a" * 64, id=123)
    monkeypatch.setattr(aws, "save", lambda r: journal.append(r["state"]))
    def send(method, path, json):
        assert method == "POST" and path == "/-/build/start"
        assert json["sha"] == HEAD and json["branch"] == "main" and json["event"] == "api_trigger"
        assert json["env"] == {"AC_RAW_ID": "123", "AC_RAW_SHA256": record["digest"]}
        posts.append(json)
        if outcome == "lost":
            raise requests.Timeout()
        return SimpleNamespace(status_code=403 if outcome == "rejected" else 200,
                               json=lambda: dict(event="api_trigger", sn="cnb-123"))
    monkeypatch.setattr(aws, "cnb", send)
    if outcome == "accepted":
        aws.start_batch(record)
        assert record["sn"] == "cnb-123"
    else:
        with pytest.raises((requests.Timeout, RuntimeError)):
            aws.start_batch(record)
    assert len(posts) == 1
    assert journal == (["uncertain"] if outcome == "lost" else ["uncertain", outcome])


def test_dispatch_checks_real_cnb_ref_and_both_heads(monkeypatch):
    api = SimpleNamespace(request=lambda *a: {"object": {"sha": HEAD}})
    branch = {"name": "refs/heads/main", "commit": {"sha": HEAD}}
    monkeypatch.setattr(aws, "cnb", lambda *a: SimpleNamespace(status_code=200, json=lambda: branch))
    aws.check_main(api, HEAD)
    branch["commit"]["sha"] = "b" * 40
    with pytest.raises(ValueError):
        aws.check_main(api, HEAD)


@pytest.mark.skipif(not hasattr(aws.os, "getuid"), reason="Linux systemd deployment")
def test_first_boot_seeds_once_with_resolvable_crawlers(tmp_path, monkeypatch):
    worker = tmp_path / "worker"
    app = tmp_path / "app"
    for name in ("scripts", "config", "crawl_state"):
        (app / name).mkdir(parents=True)
    (app / "scripts/crawl_jd.py").write_text("pass")
    (app / "crawl_state/progress.json").write_text("old")
    monkeypatch.setattr(aws, "WORKER", worker)
    monkeypatch.setattr(aws, "APP", app)
    owners = []
    monkeypatch.setattr(aws.shutil, "chown", lambda p, u, g: owners.append((p.name, u, g)))
    aws.prepare_worker()
    assert (worker / "scripts/crawl_jd.py").read_text() == "pass"
    assert (worker / "data/work").is_dir()
    assert ("progress.json", "crawl-ac", "crawl-ac") in owners
    cursor = worker / "crawl_state/progress.json"
    assert cursor.read_text() == "old"
    cursor.write_text("resumed")
    aws.prepare_worker()
    assert cursor.read_text() == "resumed"
    (worker / "scripts").unlink()
    (worker / "scripts").symlink_to(tmp_path)
    with pytest.raises(ValueError):
        aws.prepare_worker()


def test_gap_merge_excludes_old_catalogue_observations_but_checks_fresh_conflicts():
    from scripts.merge_data import gap_observations, identity_of, resolve_reading
    row = {"model": "KFR-35GW/A1", "source": "ZOL", "ac_type": "立柜式",
           "checked_at": "2026-12-28T03:17:19Z"}
    key = identity_of(row)
    assert key
    plan = {"gaps": [{"identity_key": key, "missing_sources": ["ZOL"]}]}
    end = int(datetime(2026, 12, 28, 3, 18, tzinfo=timezone.utc).timestamp())
    old = dict(row, checked_at="2026-12-01T02:11:06Z")
    items = [old] * 49 + [row]
    fresh = gap_observations(items, "ZOL", plan, end, 1)
    assert fresh == [row]
    _, _, conflicts = resolve_reading("ac_type", [{"value": "壁挂式"}, {"value": fresh[0]["ac_type"]}],
                                      key, "美的")
    assert set(conflicts) == {"壁挂式", "立柜式"}
    for origin, count, finish in [("JD", 1, end), ("ZOL", 2, end), ("ZOL", 1, end - 100),
                                  ("ZOL", 1, end + 900)]:
        with pytest.raises(ValueError):
            gap_observations(items, origin, plan, finish, count)


def test_full_artefact_floor_and_explicit_cabinet_shapes():
    from scripts.merge_data import normalized_value
    for value in ("立柜式(普通形状)", "立柜式（圆柱式设计）"):
        assert normalized_value("ac_type", value) == "立柜式"
    for value in ("圆柱式", "移动式", "中央空调", "立柜式(移动式)", "未知"):
        assert normalized_value("ac_type", value) not in ("立柜式", "壁挂式")
    with pytest.raises(ValueError):
        raw.source_info("zol.json", json.dumps({"source": "ZOL", "items": [{"source": "ZOL"}]*49}).encode())


def test_explicit_parent_batch_replay_does_not_allow_unrelated_changes():
    parent = "c" * 40
    patch = dict(sha=HEAD, parents=[dict(sha=parent)],
                 files=[dict(status="modified", filename="scripts/merge_data.py")])
    api = SimpleNamespace(request=lambda *args: patch)
    assert raw.producer_for_retry(api, HEAD, None) == HEAD
    assert raw.producer_for_retry(api, HEAD, parent) == parent
    with pytest.raises(ValueError):
        raw.producer_for_retry(api, HEAD, "b" * 40)
    patch["files"].append(dict(filename="scripts/crawl_zol.py", status="modified"))
    with pytest.raises(ValueError):
        raw.producer_for_retry(api, HEAD, parent)


def test_verified_gap_delta_is_not_published_as_a_replacement(tmp_path, monkeypatch):
    """Exercise the actual two CNB phases with one update and 49 untouched models."""
    import sys
    from scripts import merge_data as merge
    from scripts.preserve_publish_baseline import preserve
    from scripts.verify_publish_superset import regressions
    prior, catalogue = [], []
    for n in range(50):
        row = dict(source="PConline", model=f"KFR-35GW/AC{n:03}", brand="海尔",
                   ac_type="壁挂式", inverter=True, apf=5.3,
                   source_url=f"https://product.pconline.com.cn/air_condition/haier/{n+1}.html")
        prior.append(merge.merge_group(merge.identity_of(row), [row]))
        catalogue.append(dict(row, source="ZOL",
                              source_url=f"https://detail.zol.com.cn/air-condition/index{n+1}.shtml",
                              checked_at="2026-12-01T11:11:11Z"))
    catalogue[0]["checked_at"] = "2026-12-28T03:17:19Z"
    catalogue[1]["ac_type"] = "立柜式"
    baseline = {"items": prior}
    source, base, out, rejected = (tmp_path / n for n in ("source", "baseline", "delta", "reject"))
    base.write_text(json.dumps(baseline))
    end = int(datetime(2026, 12, 28, 3, 18, tzinfo=timezone.utc).timestamp())
    monkeypatch.setattr(sys, "argv", ["merge", str(source), "--gap-finished", str(end),
                                    "--baseline", str(base), "--output", str(out),
                                    "--rejected-output", str(rejected)])
    def run():
        source.write_text(json.dumps({"items": catalogue, "detail_results": {"gap_verified": 1}}))
        return merge.main()
    assert run() == 0
    delta = json.loads(out.read_bytes())
    assert len(delta["items"]) == 1
    final = preserve(delta, baseline)
    assert final["count"] == 50 and final["pipeline"]["preserved_count"] == 49
    assert {i["identity_key"] for i in final["items"]} == {i["identity_key"] for i in prior}
    assert not regressions(baseline, final)
    # A conflict on the actual fresh observation still prevents any publication.
    out.unlink()
    catalogue[0]["ac_type"] = "立柜式"
    assert run() == 1 and not out.exists()
    assert json.loads(rejected.read_bytes())["blocked"] == [prior[0]["identity_key"]]

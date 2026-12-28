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
    monkeypatch.setattr(raw.collect_sources, "process", lambda paths, gap: calls.append((paths, gap)))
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

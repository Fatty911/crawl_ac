from pathlib import Path
import pytest
import yaml

from scripts import mirror_verified_site as mirror


@pytest.fixture
def site(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    calls = []
    monkeypatch.setattr(mirror, "select_release", lambda api, allow_legacy: {"tag_name": "cnb-data-same"} if not allow_legacy else None)

    def download(api, release, patterns, dest):
        assert set(patterns) == {"verified-site.zip", "manifest.json"}
        dest.mkdir()
        (dest / "selected-release.txt").write_text(release["tag_name"])

    def prepare(archive, manifest, content):
        (content / "data").mkdir(parents=True)
        (content / mirror.MANIFEST).write_bytes(b"verified")

    def latest(api, tag, manifest):
        assert (tag, manifest) == ("cnb-data-same", b"verified")

    monkeypatch.setattr(mirror, "prepare", prepare)
    monkeypatch.setattr(mirror, "download_assets", download)
    monkeypatch.setattr(mirror, "check_latest", latest)
    monkeypatch.setattr(mirror, "validate_site", lambda path: calls.append("validate"))
    monkeypatch.setattr(mirror.subprocess, "run", lambda *a, **kw: calls.append((a, kw)))
    monkeypatch.setattr(mirror, "verify", lambda site, url, **kw: calls.append(url))
    return calls


def test_main_mismatch_prevents_all_writes(site, monkeypatch):
    def stale(*args, **kwargs):
        raise ValueError("mismatch")
    monkeypatch.setattr(mirror, "verify", stale)
    with pytest.raises(ValueError, match="mismatch"):
        mirror.plan(None)
    assert not any((mirror.ROOT / name).exists() for name in mirror.TARGETS)
    assert not site


def test_equal_sites_do_not_redeploy(site):
    mirror.plan(None)
    mirror.deploy_cloudflare(None)
    assert site[0] == mirror.MAIN
    assert not any((mirror.ROOT / name).exists() for name in mirror.TARGETS)
    assert not any(isinstance(x, tuple) for x in site)


def test_only_affected_platform_is_updated(site, monkeypatch):
    def discrepancy(path, url, **kw):
        if url == mirror.TARGETS["cloudflare"][0]:
            raise ValueError("mismatch")
    monkeypatch.setattr(mirror, "verify", discrepancy)
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "fixture-token")
    monkeypatch.setenv("CODEBERG_TOKEN", "unrelated")
    mirror.plan(None)
    assert not (mirror.ROOT / "codeberg").exists()
    mirror.deploy_cloudflare(None)
    [(args, kwargs)] = [x for x in site if isinstance(x, tuple)]
    assert "CODEBERG_TOKEN" not in kwargs["env"]
    assert "fixture-token" not in str(args)
    assert str(mirror.SITE) in args[0] and kwargs["check"]
    (mirror.ROOT / "cloudflare").write_text("cnb-data-older")
    with pytest.raises(ValueError, match="superseded"):
        mirror.deploy_cloudflare(None)
    assert len([x for x in site if isinstance(x, tuple)]) == 1


def test_cnb_mirror_event_cannot_trigger_crawls_or_new_data_releases():
    root = Path(__file__).resolve().parents[1]
    event = yaml.safe_load((root / ".cnb.yml").read_text(encoding="utf8"))["main"]["api_trigger_mirrors"]
    assert len(event) == 1 and "failStages" not in event[0]
    steps = event[0]["stages"]
    commands = "\n".join(stage["script"] for stage in steps)
    for forbidden in ("collect_sources", "publish_github_release", "HEAD:main", "--force", "ai_extract"):
        assert forbidden not in commands
    assert "mirror_verified_site.py plan" in steps[0]["script"]
    assert commands.count("mirror_verified_site.py confirm") == 2
    for urls in mirror.TARGETS.values():
        assert all("--verify-url " + url in commands for url in urls)

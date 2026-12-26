import hashlib
import io
import sys
from urllib.parse import urlsplit
import importlib.util
import json
from pathlib import Path
import stat
import zipfile

import pytest

from scripts.merge_data import merge_group, normalize_model_identity
from scripts.prepare_pages_payload import ASSETS, MANIFEST, build_manifest, validate_site
from scripts.publish_github_release import bundle_site

SPEC = importlib.util.spec_from_file_location(
    "cnb_pages_bridge", Path(__file__).resolve().parents[1] / "scripts" / "prepare_cnb_pages.py"
)
bridge = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bridge)


def payload(tmp_path, files=None, extra=None):
    manifest = json.dumps({"updatedAt": "2026-01-02T03:04:05Z", "files": files or {"latestJson": "data/latest.json"}}).encode()
    expected = tmp_path / "manifest.json"
    expected.write_bytes(manifest)
    archive = tmp_path / "verified-site.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("index.html", "<html>verified</html>")
        bundle.writestr("data/manifest.json", manifest)
        bundle.writestr("data/latest.json", b"[]")
        if extra:
            entry, content = extra
            bundle.writestr(zipfile.ZipInfo(entry) if isinstance(entry, str) else entry, content)
    return archive, expected


def test_preserves_verified_bytes_and_timestamp(tmp_path):
    archive, expected = payload(tmp_path)
    bridge.prepare(archive, expected, tmp_path / "site", baseline_only=True)
    assert (tmp_path / "site/data/manifest.json").read_bytes() == expected.read_bytes()
    assert (tmp_path / "site/data/latest.json").read_bytes() == b"[]"


@pytest.mark.parametrize("name", ["../outside", "/absolute", "data/../../outside", "C:/outside", "data%5coutside", "%2e%2e/outside"])
def test_rejects_zip_traversal_before_extraction(tmp_path, name):
    archive, expected = payload(tmp_path, extra=(name, "unsafe"))
    with pytest.raises(ValueError):
        bridge.prepare(archive, expected, tmp_path / "site")
    assert not (tmp_path / "site").exists()


def test_rejects_zip_symlink(tmp_path):
    entry = zipfile.ZipInfo("data/link")
    entry.create_system = 3
    entry.external_attr = (stat.S_IFLNK | 0o777) << 16
    archive, expected = payload(tmp_path, extra=(entry, "../outside"))
    with pytest.raises(ValueError, match="non-regular"):
        bridge.prepare(archive, expected, tmp_path / "site")


@pytest.mark.parametrize("reference", ["data/missing.json", "../outside", "https://example.com/data.json"])
def test_rejects_invalid_manifest_reference(tmp_path, reference):
    archive, expected = payload(tmp_path, files={"latestJson": reference})
    with pytest.raises(ValueError):
        bridge.prepare(archive, expected, tmp_path / "site")


def test_rejects_release_manifest_mismatch(tmp_path):
    archive, expected = payload(tmp_path)
    expected.write_bytes(b"{}")
    with pytest.raises(ValueError, match="differs"):
        bridge.prepare(archive, expected, tmp_path / "site")


def test_supports_vps_checksum_inventory(tmp_path):
    archive, expected = payload(tmp_path, files={"data/latest.json": {"sha256": hashlib.sha256(b"[]").hexdigest(), "size": 2}})
    bridge.prepare(archive, expected, tmp_path / "site", baseline_only=True)


def test_rejects_vps_checksum_mismatch(tmp_path):
    archive, expected = payload(tmp_path, files={"data/latest.json": {"sha256": "0" * 64, "size": 2}})
    with pytest.raises(ValueError, match="checksum"):
        bridge.prepare(archive, expected, tmp_path / "site")


@pytest.fixture
def current_site(tmp_path):
    site = tmp_path / "site"
    (site / "data").mkdir(parents=True)
    for name in ("index.html", "app.js", "styles.css"):
        (site / name).write_text("asset", encoding="utf-8")
    (site / "data/filter_conditions.json").write_text("{}", encoding="utf-8")
    model = "KFR-35GW/AA11"
    row = merge_group(normalize_model_identity(model), [
        {"model": model, "brand": "格力", "source": "JD", "source_product_id": "12345",
         "source_url": "https://item.jd.com/12345.html", "ac_type": "壁挂式", "inverter": True, "apf": 5.3},
    ])
    data = {"items": [row], "generated_at": "2026-12-01", "count": 1}
    (site / "data/latest.json").write_text(json.dumps(data), encoding="utf-8")
    (site / MANIFEST).write_text(json.dumps(build_manifest(site)), encoding="utf-8")
    return site


def test_archive_accepts_old_release_only_as_baseline(tmp_path, monkeypatch):
    archive, expected = payload(tmp_path)
    args = ["prepare", "--archive", str(archive), "--manifest", str(expected), "--site"]
    monkeypatch.setattr(sys, "argv", [*args, str(tmp_path / "baseline"), "--baseline-only"])
    bridge.main()
    monkeypatch.setattr(sys, "argv", [*args, str(tmp_path / "deploy")])
    with pytest.raises(ValueError, match="baseline-only"):
        bridge.main()


def test_current_archive_round_trip_and_tamper(current_site, tmp_path):
    archive = tmp_path / "verified-site.zip"
    destination = tmp_path / "staged"
    bundle_site(current_site, archive)
    bridge.prepare(archive, current_site / MANIFEST, destination)
    verified = validate_site(destination)
    assert set(verified["assets"]) == ASSETS
    assert verified["sourceCounts"] == {"JD": 1}
    (destination / "data/filter_conditions.json").write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError):
        validate_site(destination)


class Response(io.BytesIO):
    def __init__(self, url, body):
        super().__init__(body)
        self.url = url

    def geturl(self):
        return self.url

    def read(self, size=-1):
        assert 0 < size <= 256 * 1024
        return super().read(size)


def test_verify_retries_stale_manifest(current_site, monkeypatch):
    requests = []

    def fetch(request, timeout):
        requests.append(request)
        name = urlsplit(request.full_url).path.removeprefix("/project/") or "index.html"
        data = b"{}" if len(requests) == 1 else (current_site / name).read_bytes()
        return Response(request.full_url, data)

    monkeypatch.setattr(bridge.urllib.request, "urlopen", fetch)
    report = bridge.verify(current_site, "https://pages.example/project/", attempts=2, interval=0)
    assert report["attempts"] == 2 and len(requests) == len(ASSETS) + 2
    assert requests[0].get_header("User-agent")
    assert requests[0].get_header("Cache-control") == "no-cache"


@pytest.mark.parametrize("bad_asset", [MANIFEST, *sorted(ASSETS)])
def test_verify_fails_for_permanent_mismatch(current_site, monkeypatch, bad_asset):
    def fetch(request, timeout):
        name = urlsplit(request.full_url).path.lstrip("/") or "index.html"
        data = (current_site / name).read_bytes()
        return Response(request.full_url, data if name != bad_asset else b"!" + data[1:])

    monkeypatch.setattr(bridge.urllib.request, "urlopen", fetch)
    with pytest.raises(ValueError, match="did not match"):
        bridge.verify(current_site, "https://pages.example/", attempts=1)


def test_mirror_failure_reported_independently(current_site, monkeypatch):
    def check(site, url):
        if url == "bad":
            raise ValueError("CDN stale")
        return {"ok": True}

    monkeypatch.setattr(bridge, "verify", check)
    result = bridge.verify_sites(current_site, ["bad", "good"])
    assert not result["ok"]
    assert result["sites"]["bad"]["error"] == "CDN stale"
    assert result["sites"]["good"]["ok"]


def test_rehashed_unsafe_archive_cannot_be_deployed(current_site, tmp_path):
    path = current_site / "data/latest.json"
    data = json.loads(path.read_bytes())
    data["items"][0]["apf"] = 4.9
    path.write_text(json.dumps(data), encoding="utf-8")
    manifest = build_manifest(current_site, baseline_only=True)
    (current_site / MANIFEST).write_text(json.dumps(manifest), encoding="utf-8")
    archive = tmp_path / "verified-site.zip"
    bundle_site(current_site, archive)
    bridge.prepare(archive, current_site / MANIFEST, tmp_path / "historical", baseline_only=True)
    with pytest.raises(ValueError, match="invalid release payload"):
        bridge.prepare(archive, current_site / MANIFEST, tmp_path / "deploy")


def test_browser_rejects_stale_response_even_after_readback(current_site):
    from types import SimpleNamespace
    from unittest.mock import Mock
    from scripts.pages_verify import inspect

    base = "https://pages.example/catalog/"
    manifest = (current_site / MANIFEST).read_bytes()
    page = Mock(url=base)
    page.request.get.return_value = SimpleNamespace(ok=True, body=lambda: manifest, json=lambda: json.loads(manifest))

    def subscribe(event, callback):
        if event == "response":
            for name in ASSETS:
                data = b"stale" if name == "data/latest.json" else (current_site / name).read_bytes()
                url = base + ("" if name == "index.html" else name)
                callback(SimpleNamespace(url=url, ok=True, body=lambda data=data: data))

    page.on.side_effect = subscribe
    with pytest.raises(ValueError, match="stale browser asset: data/latest.json"):
        inspect(page, base, manifest, 1, {})


def test_rendered_count_does_not_hide_replaced_identity():
    from unittest.mock import Mock
    from scripts.pages_verify import rendered

    page = Mock()
    page.locator.return_value.evaluate.return_value = [2, 2]
    page.locator.return_value.evaluate_all.return_value = ["right", "wrong"]
    with pytest.raises(ValueError, match="rendered identities"):
        rendered(page, 2, {"right", "missing"})


def test_pages_api_origin_is_upgraded_before_any_request():
    assert bridge.site_url("http://ac.jiucai.eu.org/") == "https://ac.jiucai.eu.org/"
    with pytest.raises(ValueError):
        bridge.site_url("http://ac.jiucai.eu.org.example.org/")


def test_known_cdn_script_is_verified_in_addition_to_the_original_html(monkeypatch):
    base = bridge.INSIGHTS_SITE
    original = b"<body>\n<p>catalogue</p>\n</body>\n</html>\n"
    expected = bridge.descriptor(original)
    tag = b'<script src="https://static.cloudflareinsights.com/beacon.min.js/example"></script>'
    monkeypatch.setattr(bridge, "INSIGHTS_SIZE", len(tag))
    monkeypatch.setattr(bridge, "INSIGHTS_SHA256", hashlib.sha256(tag).hexdigest())
    served = original.replace(b"</body>", tag + b"\n</body>")
    assert bridge.verify_body(base, "index.html", original, expected) == "exact"
    assert "pinned" in bridge.verify_body(base, "index.html", served, expected)
    for bad in [served.replace(b"catalogue", b"catalogXx"), served.replace(b"example", b"changed"),
                served.replace(tag, tag + tag), tag + b"\n" + original,
                served.replace(b"</body>", b"!</body>")]:
        with pytest.raises(ValueError):
            bridge.verify_body(base, "index.html", bad, expected)
    for site, name in [(base, "app.js"), (base + "other/", "index.html"),
                       ("https://ac2.jiucai.eu.org/", "index.html")]:
        with pytest.raises(ValueError):
            bridge.verify_body(site, name, served, expected)
    for response, accepted in [(served, True), (original, True), (served + b"!", False)]:
        monkeypatch.setattr(bridge.urllib.request, "urlopen",
                            lambda req, timeout: Response(req.full_url, response))
        if accepted:
            assert bridge.readback(base, "index.html", expected, float("inf"))
        else:
            with pytest.raises(ValueError):
                bridge.readback(base, "index.html", expected, float("inf"))

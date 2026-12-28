import json
from pathlib import Path
import shutil
import subprocess
import sys

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
# CNB mounts the checkout at /workspace. The directory name is not a repo ID.
REPO = "Fatty911/crawl_ac"
MINIMUM = 50
BASELINE = "baseline/ac-latest.json"


def baseline_stages():
    workflow = yaml.safe_load((ROOT / ".cnb.yml").read_text(encoding="utf-8"))
    stages = []
    for pipelines in workflow["main"].values():
        if not isinstance(pipelines, list):
            continue
        for pipeline in pipelines:
            for stage in pipeline.get("stages", []):
                if stage["name"] == "获取线上发布基线":
                    stages.append(stage)
    return stages


def test_all_baseline_entrypoints_require_latest_complete_immutable_release():
    stages = baseline_stages()
    assert len(stages) == 1
    for stage in stages:
        script = stage["script"]
        assert f"download_verified_release.py --repo {REPO} --no-legacy" in script
        assert script.index("download_verified_release.py") < script.index("prepare_cnb_pages.py") < script.index("shutil.copyfile")
        assert "--manifest /tmp/cnb-verified-baseline-assets/manifest.json" in script
        assert "curl " not in script and "docs/data/latest.json" not in script
        assert "|| true" not in script
        shell = shutil.which("bash")
        if shell:
            subprocess.run([shell, "-n", "-c", script], check=True)


def exercise_baseline(tmp_path, count, index):
    rows = [{"identity": str(i), "source_id": str(i), "atomic_source_names": ["fixture"], "商品": "真实保留字段"}
            for i in range(count)]
    payload = {"items": rows, "generated_at": "2026-01-01T00:00:00Z"}
    verified = tmp_path / "verified"
    data = verified / "data"
    data.mkdir(parents=True)
    selected = data / "complete.json"
    encoded = json.dumps(payload, ensure_ascii=False, indent=1).encode("utf-8")
    selected.write_bytes(encoded)
    files = {"latestJson": "data/complete.json", "filteredJson": "data/filtered.json"}
    (data / "filtered.json").write_text("[]", encoding="utf-8")
    (data / "manifest.json").write_text(json.dumps({"files": files}), encoding="utf-8")
    stage = baseline_stages()[index]
    script = stage["script"].split("python - <<'PY'\n", 1)[1].split("\nPY", 1)[0]
    script = script.replace("/tmp/cnb-verified-baseline-site", verified.as_posix())
    target = tmp_path / "baseline-output.json"
    script = script.replace(BASELINE, target.as_posix())
    process = subprocess.run([sys.executable, "-c", script], cwd=tmp_path, text=True, capture_output=True)
    return process, target, encoded


@pytest.mark.parametrize("index", [0])
def test_verified_baseline_preserves_full_payload_bytes_and_identity(tmp_path, index):
    process, target, expected = exercise_baseline(tmp_path, MINIMUM, index)
    assert process.returncode == 0, process.stderr
    assert target.read_bytes() == expected


@pytest.mark.parametrize("index", [0])
def test_empty_or_undersized_verified_baseline_fails_instead_of_using_old_data(tmp_path, index):
    process, target, _ = exercise_baseline(tmp_path, MINIMUM - 1, index)
    assert process.returncode != 0
    assert "verified baseline incomplete" in process.stderr
    assert not target.exists()


def test_mirrors_are_checked_after_event_publication():
    branches = yaml.safe_load((ROOT / ".cnb.yml").read_text(encoding="utf-8"))["main"]
    assert not any(k.startswith("crontab:") for k in branches)
    for event in ("api_trigger",):
        pipeline = branches[event][0]
        stages = pipeline["stages"]
        names = [stage["name"] for stage in stages]
        title = "逐站校验发布文件与筛选行为"
        assert title not in [stage["name"] for stage in pipeline.get("failStages", [])]
        assert names.index(title) > names.index("发布到Codeberg Pages") > names.index("发布到Cloudflare Pages")
        verify = stages[names.index(title)]["script"]
        for host in ("ac2.jiucai.eu.org", "crawl-ac.pages.dev", "ac3.jiucai.eu.org"):
            assert "--verify-url https://" + host in verify
            assert "--url https://" + host in verify
        assert 'exit "$status"' in verify

import json
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_report_counts_ac_admission_and_hardware_evidence(tmp_path):
    raw = tmp_path / "raw.json"
    merged = tmp_path / "merged.json"
    rejected = tmp_path / "rejected.json"
    output = tmp_path / "report.json"
    item = {
        "identity_key": "kfr35gw/x170",
        "model": "KFR-35GW/X170",
        "ac_type": "壁挂式",
        "inverter": True,
        "apf": 5.3,
        "coil_rows": "双排",
        "hardware_evidence": {"coil_rows": {"model": "KFR-35GW/X170", "value": "双排",
                                             "url": "https://example.org/teardown/1"}},
        "source_urls": ["https://detail.zol.com.cn/air-condition/index32012.shtml"],
        "source": "ZOL",
        "atomic_source_names": ["ZOL"],
    }
    raw.write_text(json.dumps([item]), encoding="utf-8")
    merged.write_text(json.dumps({"items": [item]}), encoding="utf-8")
    rejected.write_text("[]", encoding="utf-8")

    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "analysis" / "merge_evidence_report.py"),
            "--raw",
            str(raw),
            "--merged",
            str(merged),
            "--rejected",
            str(rejected),
            "--output",
            str(output),
        ],
        cwd=ROOT,
        text=True,
        capture_output=True,
    )

    assert result.returncode == 0, result.stderr
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["raw"][0]["source"] == "ZOL"
    assert report["raw"][0]["positive_evidence"] == {
        "ac_type": 1, "model": 1, "inverter": 1, "apf": 1, "apf_qualified": 1,
        "coil_rows": 1, "throttle_type": 0,
    }
    assert report["verified_link_counts"] == {"1": 1}
    assert report["missing_by_source"]["ZOL"] == 0
    assert report["missing_by_source"]["JD"] == 1

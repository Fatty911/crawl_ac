"""AWS to CNB handoff. Only named source JSON can cross this boundary."""
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys

from . import collect_sources
from .download_verified_release import download_assets, select_release, valid_tag
from .publish_github_release import GitHub

REPO = "Fatty911/crawl_ac"
INDEX = "aws-raw.json"
SOURCES = dict(pconline="PConline", zol="ZOL", jd="JD", jd_tower="JD",
               suning="Suning", gree="Gree", leader="Leader", midea="MideaMall")
WORK = Path("data/work")
BASE = Path("/tmp/cnb-verified-baseline-assets/selected-release.txt")
MAX_BYTES = 64 * 1024 * 1024


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def source_info(name, data):
    require(name.endswith(".json") and name[:-5] in SOURCES and 0 < len(data) <= MAX_BYTES,
            "unexpected AWS asset")
    source = SOURCES[name[:-5]]
    doc = json.loads(data)
    rows = doc["items"]
    require(doc["source"] == source and isinstance(rows, list) and len(rows) >= 50
            and all(isinstance(row, dict) and row.get("source") == source for row in rows),
            "incomplete or mixed-source AWS artifact")
    return {"size": len(data), "sha256": sha(data), "rows": len(rows)}


def validate(index, head, baseline, now):
    require(re.fullmatch("[0-9a-f]{40}", head) and index["commit"] == head
            and index["repository"] == REPO and index["schema"] == 1, "wrong producer")
    require(valid_tag(baseline) and index["baseline"] == baseline, "baseline changed")
    require(type(index["finished"]) is int and 0 <= now - index["finished"] < 16 * 3600,
            "stale or future AWS batch")
    mode = index["mode"]
    require(mode in ("regular", "gaps"), "unknown mode")
    assets = index["assets"]
    allowed = collect_sources.GAPS if mode == "gaps" else SOURCES
    require(isinstance(assets, dict) and set(assets) <= {k + ".json" for k in allowed}
            and (assets or mode == "gaps"), "invalid source set")
    for item in assets.values():
        require(type(item["size"]) is int and 0 < item["size"] <= MAX_BYTES
                and type(item["rows"]) is int and item["rows"] >= 50
                and re.fullmatch("[0-9a-f]{64}", item["sha256"]), "invalid source descriptor")


def asset_map(release):
    entries = release["assets"]
    result = {a["name"]: a for a in entries}
    require(len(entries) == len(result), "duplicate raw assets")
    for name, item in result.items():
        limit = 16384 if name == INDEX else MAX_BYTES
        require(name == INDEX or name in {key + ".json" for key in SOURCES}, "unexpected asset")
        require(item["state"] == "uploaded" and 0 < item["size"] <= limit
                and re.fullmatch("sha256:[0-9a-f]{64}", item.get("digest") or ""), "invalid upload")
    return result


def verify_release(release, head, digest):
    require(release["draft"] is True and release["prerelease"] is True
            and release["target_commitish"] == head
            and release["tag_name"] == "aws-ac-" + digest, "wrong raw release")
    assets = asset_map(release)
    require(assets[INDEX]["digest"] == "sha256:" + digest, "wrong AWS manifest")
    return assets


def verify_assets(assets, index):
    require(set(assets) == set(index["assets"]) | {INDEX}, "incomplete AWS batch")
    for name, info in index["assets"].items():
        require(assets[name]["digest"] == "sha256:" + info["sha256"]
                and assets[name]["size"] == info["size"], "AWS asset mismatch")


def live_head(api):
    return api.request("GET", "/git/ref/heads/main")["object"]["sha"]


def producer_for_retry(api, head, requested):
    """Explicit replay of the immediately preceding batch after a consumer-only fix."""
    if not requested:
        return head
    require(re.fullmatch("[0-9a-f]{40}", requested), "invalid producer revision")
    change = api.request("GET", "/commits/" + head)
    allowed = {"scripts/merge_data.py", "scripts/collect_sources.py", "scripts/aws_raw.py",
               "tests/test_aws_handoff.py"}
    require(change["sha"] == head and [p["sha"] for p in change["parents"]] == [requested]
            and 0 < len(change["files"]) <= len(allowed)
            and all(f["status"] == "modified" and f["filename"] in allowed for f in change["files"]),
            "unrelated producer or processing change")
    print("Explicit raw replay", requested, "consumer", head)
    return requested


def consume(api, release_id, digest, head, baseline, now, replay=None):
    marker = WORK / "inputs.json"
    marker.unlink(missing_ok=True)
    require(re.fullmatch("[1-9][0-9]{0,15}", release_id) and re.fullmatch("[0-9a-f]{64}", digest),
            "missing AWS batch identity")
    require(live_head(api) == head, "CNB checkout differs from GitHub main")
    release = api.request("GET", "/releases/" + release_id)
    producer = producer_for_retry(api, head, replay)
    assets = verify_release(release, producer, digest)
    destination = WORK / ("aws-" + digest)
    destination.mkdir(parents=True, exist_ok=False)
    download_assets(api, release, [INDEX], destination)
    raw = (destination / INDEX).read_bytes()
    require(sha(raw) == digest, "manifest mismatch")
    index = json.loads(raw)
    verify_assets(assets, index)
    tag = "cnb-data-aws-" + digest
    if api.get_release(tag) is not None:
        select_release(api, tag, allow_legacy=False)
        print("Already published", tag)
        return
    validate(index, producer, baseline, now)
    files = index["assets"]
    if not files:
        needs = json.loads((WORK / "gap-plan.json").read_bytes())["by_source"]
        require(all(needs[SOURCES[k]] == 0 for k in collect_sources.GAPS), "empty gap batch")
        print("No source gaps")
        return
    download_assets(api, release, list(files), destination)
    for name, expected in files.items():
        require(source_info(name, (destination / name).read_bytes()) == expected, "source mismatch")
    collect_sources.process([destination / name for name in files], index["mode"] == "gaps", index["finished"])
    print("Verified AWS batch", release_id, digest, "sources", list(files))


def main():
    token = os.getenv("GITHUB_PAT") or os.getenv("GH_TOKEN") or os.getenv("GITHUB_TOKEN")
    require(token, "GitHub release credentials unavailable")
    api = GitHub(REPO, token)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    digest = os.environ["AC_RAW_SHA256"]
    baseline = BASE.read_text().strip()
    if sys.argv[1:] == ["consume"]:
        consume(api, os.environ["AC_RAW_ID"], digest, head, baseline,
                int(datetime.now(timezone.utc).timestamp()), os.getenv("AC_REPLAY_PRODUCER"))
    elif sys.argv[1:] == ["check-publish"]:
        require(re.fullmatch("[0-9a-f]{64}", digest) and live_head(api) == head and
                select_release(api, allow_legacy=False)["tag_name"] == baseline, "publication superseded")
    else:
        raise ValueError("unknown AWS input operation")


if __name__ == "__main__":
    main()

"""Serial AWS acquisition: one Mihomo selector, bounded source processes."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import time

if __package__:
    from . import suning_quarantine as quarantine
else:
    import suning_quarantine as quarantine


REGULAR = {"pconline": 900, "zol": 780, "jd": 420, "suning": 600,
           "leader": 240, "gree": 420, "midea": 360, "jd_tower": 300}
GAPS = {"pconline": 120, "zol": 150, "jd": 120, "suning": 150}


def improves(item, prior):
    if prior is None or set(item["source_urls"]) - set(prior["source_urls"]):
        return True
    for field, facts in item["field_evidence"].items():
        known = {(f.get("url"), str(f["value"])) for f in prior["field_evidence"].get(field, [])}
        if any(f.get("url") and (f["url"], str(f["value"])) not in known for f in facts):
            return True
    return False


def acquire(mode, directory):
    Path("data/work/inputs.json").unlink(missing_ok=True)
    day = datetime.now(timezone(timedelta(hours=8))).day
    gap = mode == "gaps" or (mode == "auto" and day not in (3, 18))
    budget = GAPS if gap else REGULAR
    plan = Path("data/work/gap-plan.json")
    needs = json.loads(plan.read_bytes())["by_source"]
    if gap:
        names = {"jd": "JD", "zol": "ZOL", "pconline": "PConline", "suning": "Suning"}
        if any(type(needs.get(name)) is not int or needs[name] < 0 for name in names.values()):
            raise ValueError("invalid source gap counts")
        budget = {source: seconds for source, seconds in GAPS.items() if needs[names[source]]}
        if not budget:
            print("No gaps. Keep the current publication.")
            return [], gap
    env = dict(os.environ, AC_GAP_PLAN=str(plan), AC_GAP_ONLY=str(int(gap)), AC_GAP_HOURLY_LIMIT="24")
    deadline = time.monotonic() + (720 if gap else 4200)
    files = []
    for source, seconds in budget.items():
        left = int(deadline - time.monotonic())
        if left <= 15:
            break
        path = directory / f"{source}.json"
        seconds = min(seconds, left - 10)
        command = [sys.executable, "-u", f"scripts/crawl_{source}.py", "--output", str(path),
                   "--time-budget", str(seconds), "--min-records", "50"]
        if source == "jd_tower":
            command += ["--rank-ids", "687338,3842154,686932,680925,687754,3842156,1883785,687312"]
        if source in ("gree", "midea"):
            command += ["--proxy", os.environ["HTTPS_PROXY"]]
        print("Collect", source, "seconds", seconds, flush=True)
        try:
            rc = subprocess.run(command, env=env, timeout=seconds + 10).returncode
        except subprocess.TimeoutExpired:
            print("timed out:", source)
            continue
        # Exit 10 is a saved cursor. A partial batch must still meet the same
        # quality bar; other failures and orphaned files are never imported.
        if rc not in (0, 10) or not path.exists():
            print("source unavailable:", source, rc)
            continue
        data = json.loads(path.read_bytes())
        if len(data.get("items", [])) < 50:
            raise ValueError(f"incomplete {source} artifact")
        files.append(path)
    if not files:
        raise RuntimeError("no complete source artifacts")
    return files, gap


def process(files, gap, finished):
    """Only the CI consumer can merge verified source files into a candidate."""
    marker = Path("data/work/inputs.json")
    marker.unlink(missing_ok=True)
    added, retired = 0, []
    for path in files:
        data = json.loads(Path(path).read_bytes())
        if Path(path).stem == "suning":
            retired.extend(data.get("suning_quarantine", []))
        added += data.get("detail_results", {}).get("gap_verified", 0)
    if not files:
        raise RuntimeError("no complete source artifacts")
    if gap:
        previous = json.loads(Path("baseline/current.json").read_bytes())
        known = quarantine.ledger(previous)
        new_retirements = any(record not in known for record in
                              quarantine.entries(retired + quarantine.local_entries()))
        if not added and not new_retirements:
            print("No new verified gap observations. Keep current release.")
            return
    subprocess.run([sys.executable, "scripts/merge_data.py", *files, "--baseline", "baseline/current.json",
                    "--output", "data/work/candidate.json", "--rejected-output", "data/work/rejected.json",
                    "--min-source-records", "50", *(["--gap-finished", str(finished)] if gap else [])], check=True)
    if gap and not new_retirements:
        old = {item["identity_key"]: item for item in previous["items"]}
        new = json.loads(Path("data/work/candidate.json").read_bytes())["items"]
        if not any(improves(item, old.get(item["identity_key"])) for item in new):
            print("No accepted links or new facts. Keep current publication.")
            return
    marker.write_text(json.dumps(list(map(str, files))), encoding="utf-8")

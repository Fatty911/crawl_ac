"""AWS control plane. No merging, AI, branch writes or Pages publication."""
from datetime import datetime
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time

import requests

from . import aws_raw as raw
from .analyze_single_source import analyze
from .aws_collect import BEIJING, schedule
from .download_verified_release import download_assets, select_release
from .prepare_cnb_pages import prepare

STATE = Path("/var/lib/crawl-ac")
APP = Path("/opt/crawl-ac")
WORKER = STATE / "worker"
JOURNAL = STATE / "dispatch.json"
API = "https://api.cnb.cool/xuerui911-mirror/crawl_ac"
PROXY = "http://127.0.0.1:47890"


def save(record):
    temp = JOURNAL.with_suffix(".tmp")
    with temp.open("w", encoding="utf8") as f:
        json.dump(record, f)
        f.flush()
        os.fsync(f.fileno())
    temp.replace(JOURNAL)
    fd = os.open(STATE, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def cnb(method, path, **kwargs):
    key = (Path(os.environ["CREDENTIALS_DIRECTORY"]) / "build").read_text().strip()
    return requests.request(method, API + path, allow_redirects=False, timeout=40,
                            headers={"Authorization": "Bearer " + key,
                                     "Accept": "application/vnd.cnb.api+json"}, **kwargs)


def check_main(api, head):
    raw.require(raw.live_head(api) == head, "deploy the reviewed GitHub main before collecting")
    response = cnb("GET", "/-/git/branches/main")
    raw.require(response.status_code == 200 and response.json()["name"] == "refs/heads/main"
                and response.json()["commit"]["sha"] == head,
                "CNB main differs from producer")


def start_batch(record):
    body = {"event": "api_trigger", "branch": "main", "sha": record["commit"],
            "title": "AWS AC " + record["digest"],
            "env": {"AC_RAW_ID": str(record["id"]), "AC_RAW_SHA256": record["digest"]}}
    for attempt in range(3):
        # Timeout or a lost receipt must never lead to a second blind POST.
        record["state"] = "uncertain"
        save(record)
        response = cnb("POST", "/-/build/start", json=body)
        if response.status_code in (400, 401, 403, 404, 422, 429):
            record["state"] = "rejected"
            save(record)
            if response.status_code == 429 and attempt < 2:
                time.sleep(15 * (attempt + 1))
                continue
            raise RuntimeError(f"CNB dispatch rejected ({response.status_code})")
        raw.require(response.status_code == 200, "check CNB build history before retry")
        data = response.json()
        raw.require(data.get("event") == "api_trigger" and re.fullmatch("cnb-[a-zA-Z0-9-]+", data["sn"]),
                    "unknown CNB receipt")
        record.update(state="accepted", sn=data["sn"])
        save(record)
        print("CNB accepted", data["sn"], record["digest"])
        return


def prepare_worker():
    """The worker reads immutable code and may write only its batch and cursors."""
    for folder in (WORKER, WORKER / "data", WORKER / "data/work"):
        folder.mkdir(exist_ok=True)
        raw.require(not folder.is_symlink() and folder.stat().st_uid == os.getuid(),
                    "unexpected worker directory owner")
        folder.chmod(0o755)
    for part in ("scripts", "config"):
        link = WORKER / part
        target = APP / part
        if not link.is_symlink():
            link.symlink_to(target, target_is_directory=True)
        raw.require(link.readlink() == target and target.is_dir(), "unexpected worker code")
    state = WORKER / "crawl_state"
    if not state.exists():
        seed = WORKER / "crawl_state.seed"
        shutil.copytree(APP / "crawl_state", seed)
        for entry in [*seed.rglob("*"), seed]:
            entry.chmod(0o700 if entry.is_dir() else 0o600)
            shutil.chown(entry, "crawl-ac", "crawl-ac")
        seed.rename(state)
    raw.require(state.is_dir() and not state.is_symlink(), "invalid cursor directory")
    shutil.chown(state, "crawl-ac", "crawl-ac")


def run_collector(mode):
    # A separate unprivileged process has no access to gh, subscriptions or CNB.
    host = socket.gethostbyname("api.github.com")
    subprocess.run(["systemctl", "start", "crawl-ac-mihomo.service"], check=True, timeout=140)
    try:
        for _ in range(25):
            try:
                with socket.create_connection(("127.0.0.1", 49090), timeout=1):
                    break
            except OSError:
                time.sleep(1)
        else:
            raise RuntimeError("Mihomo controller unavailable")
        env = {"PROXY_ENABLED": "true", "AC_AWS_COLLECTOR": "1",
               "HTTP_PROXY": PROXY, "HTTPS_PROXY": PROXY, "http_proxy": PROXY, "https_proxy": PROXY,
               "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost",
               "MIHOMO_CONTROLLER": "http://127.0.0.1:49090", "AC_EGRESS_PROBE": host,
               "PLAYWRIGHT_BROWSERS_PATH": "/opt/crawl-ac-runtime/browsers", "PYTHONDONTWRITEBYTECODE": "1"}
        props = ["User=crawl-ac", "Group=crawl-ac", "ProtectHome=yes", "ProtectSystem=strict",
                 "PrivateTmp=yes", "NoNewPrivileges=yes", "UMask=0077", "IPAddressDeny=any",
                 "IPAddressAllow=localhost", "RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6",
                 "MemoryMax=1500M", "TasksMax=96", "CPUQuota=120%",
                 "RuntimeMaxSec=" + ("780" if mode == "gaps" else "4300"),
                 "ReadWritePaths=" + str(WORKER)]
        subprocess.run(["systemd-run", "--unit=crawl-ac-fetch", "--collect", "--wait",
                        "--working-directory=" + str(WORKER), *["-p" + p for p in props],
                        *["--setenv=" + k + "=" + v for k, v in env.items()],
                        sys.executable, "-B", "-m", "scripts.aws_collect", mode], check=True)
    finally:
        subprocess.run(["systemctl", "stop", "crawl-ac-mihomo.service"], check=True)


def pack(batch, folder, mode, head, baseline):
    names = json.loads((batch / "completed.json").read_bytes())
    raw.require(isinstance(names, list) and len(names) == len(set(names))
                and set(names) <= {k + ".json" for k in raw.SOURCES}, "invalid batch completion")
    assets = {}
    for name in names:
        path = batch / name
        raw.require(not path.is_symlink() and path.is_file() and path.stat().st_size <= raw.MAX_BYTES,
                    "invalid batch file")
        data = path.read_bytes()
        assets[name] = raw.source_info(name, data)
        (folder / name).write_bytes(data)
    index = dict(schema=1, repository=raw.REPO, commit=head, baseline=baseline,
                 mode=mode, finished=int(time.time()), assets=assets)
    raw.validate(index, head, baseline, int(time.time()))
    data = json.dumps(index, sort_keys=True).encode()
    (folder / raw.INDEX).write_bytes(data)
    return index, raw.sha(data)


def deliver(api, index, digest, folder, record):
    head = index["commit"]
    check_main(api, head)
    raw.require(select_release(api, allow_legacy=False)["tag_name"] == index["baseline"], "stale baseline")
    release = api.request("POST", "/releases", dict(tag_name="aws-ac-" + digest, target_commitish=head,
                          name="AWS AC raw " + digest, draft=True, prerelease=True, make_latest="false"))
    for name in [*index["assets"], raw.INDEX]:
        api.upload(release, name, folder / name)
    stored = api.request("GET", f"/releases/{release['id']}")
    raw.verify_assets(raw.verify_release(stored, head, digest), index)
    record.update(id=release["id"], digest=digest, state="ready")
    save(record)
    check_main(api, head)
    start_batch(record)


def execute(requested):
    head = (APP / "PRODUCER").read_text().strip()
    raw.require(re.fullmatch("[0-9a-f]{40}", head), "invalid producer")
    prior = json.loads(JOURNAL.read_bytes()) if JOURNAL.exists() else {}
    today = datetime.now(BEIJING).date().isoformat()
    if prior.get("state") == "uncertain":
        raise RuntimeError("ambiguous receipt, reconcile CNB history against the stored digest")
    retry = requested == "retry"
    if not retry:
        mode = schedule(datetime.now(BEIJING), requested)
        if mode is None or prior.get("date") == today:
            print("Outside automatic window or already attempted today")
            return
    token = subprocess.check_output(["gh", "auth", "token", "--hostname", "github.com"], text=True).strip()
    api = raw.GitHub(raw.REPO, token)
    check_main(api, head)
    if retry:
        raw.require(prior.get("state") in ("ready", "rejected") and prior["commit"] == head
                    and prior["date"] == today, "not a retryable dispatch")
        release = api.request("GET", f"/releases/{prior['id']}")
        raw.verify_release(release, head, prior["digest"])
        start_batch(prior)
        return
    prepare_worker()
    with tempfile.TemporaryDirectory(dir=STATE) as tmp:
        root = Path(tmp)
        release = select_release(api, allow_legacy=False)
        download_assets(api, release, ["verified-site.zip", "manifest.json"], root)
        prepare(root / "verified-site.zip", root / "manifest.json", root / "site", baseline_only=True)
        plan = analyze(json.loads((root / "site/data/latest.json").read_bytes()))
        raw.require(plan["eligible"] >= 50, "incomplete collection baseline")
        path = WORKER / "data/work/gap-plan.json"
        path.unlink(missing_ok=True)
        with path.open("x") as stream:
            json.dump(plan, stream)
        path.chmod(0o644)
        batch = WORKER / "batch"
        if batch.exists():
            raw.require(batch.is_dir() and not batch.is_symlink(), "unsafe batch directory")
            batch.rename(STATE / ("previous-" + str(time.time_ns())))
        batch.mkdir(mode=0o700)
        shutil.chown(batch, "crawl-ac", "crawl-ac")
        if schedule(datetime.now(BEIJING), requested) != mode:
            print("Automatic start window closed")
            return
        record = dict(date=today, state="collecting", commit=head)
        save(record)
        run_collector(mode)
        completed = batch / "completed.json"
        raw.require(not completed.is_symlink() and completed.is_file() and completed.stat().st_size < 1024,
                    "no confirmed collection")
        index, digest = pack(batch, root, mode, head, release["tag_name"])
        print("AWS raw", {n: v["rows"] for n, v in index["assets"].items()}, flush=True)
        deliver(api, index, digest, root, record)


if __name__ == "__main__":
    import fcntl
    with (STATE / "pipeline.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        execute(sys.argv[1])

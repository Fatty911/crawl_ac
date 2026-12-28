"""Run as the isolated AWS collector, without deployment credentials."""
import contextlib
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import socket
import sys

from .collect_sources import acquire
from .node_rotator import make_rotator, required_proxy

BEIJING = timezone(timedelta(hours=8))


def schedule(now, requested):
    local = now.astimezone(BEIJING)
    minute = local.hour * 60 + local.minute
    if requested == "auto":
        if not 570 <= minute < 600:
            return None
        return "regular" if local.day in (3, 18) else "gaps"
    if requested not in ("gaps", "regular"):
        raise ValueError("unknown collection mode")
    # Keep a buffer for shutdown before lunch or the end of the afternoon.
    minutes = 75 if requested == "regular" else 15
    if any(start <= minute and minute + minutes < stop for start, stop in [(540, 720), (840, 1080)]):
        return requested
    raise ValueError("outside Beijing daytime collection window")


def prepare_mihomo():
    from .setup_proxy_runtime import parse_nodes, parse_proxy_secret
    credential = Path(os.environ["CREDENTIALS_DIRECTORY"]) / "subscriptions"
    with open(os.devnull, "w") as sink, contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
        urls, excluded = parse_proxy_secret(credential.read_text())
        if not urls or not all(url.startswith("https://") for url in urls):
            raise ValueError("missing secure subscription")
        nodes = parse_nodes(urls, excluded)
    routes = {}
    supported = {"ss", "ssr", "trojan", "vmess", "vless", "hysteria", "hysteria2", "tuic", "anytls"}
    for n in nodes:
        if n.get("type") in supported and n.get("server") and n.get("port") and not n.get("dialer-proxy"):
            routes.setdefault((n["server"], str(n["port"])), n)
    if len(routes) < 2:
        raise ValueError("not enough distinct subscription nodes")
    pool = [dict(n, name=f"ac-route-{i}") for i, n in enumerate(routes.values())]
    config = {"mixed-port": 47890, "allow-lan": False, "bind-address": "127.0.0.1",
              "external-controller": "127.0.0.1:49090", "mode": "rule", "log-level": "silent",
              "rules": ["MATCH,PROXY"], "proxies": pool,
              "proxy-groups": [{"name": "PROXY", "type": "select", "proxies": [p["name"] for p in pool]}]}
    Path("/run/crawl-ac-mihomo/config.yaml").write_text(json.dumps(config))
    print("private airport routes", len(pool))


def worker(mode):
    if not schedule(datetime.now(BEIJING), mode) or os.getenv("AC_AWS_COLLECTOR") != "1":
        raise ValueError("invalid AWS collector environment")
    required_proxy()
    # The controller resolves GitHub over HTTPS before this test. A TCP
    # connection to that same public service must fail inside the unit.
    with socket.socket() as probe:
        probe.settimeout(3)
        try:
            probe.connect((os.environ["AC_EGRESS_PROBE"], 443))
        except (PermissionError, TimeoutError):
            pass
        else:
            raise RuntimeError("external connection allowed outside proxy")
    rotator = make_rotator()
    if rotator.node_count < 2 or rotator.rotate() == rotator.rotate():
        raise RuntimeError("node switching unavailable")
    print("AWS proxy ready", rotator.summary(), flush=True)
    out = Path("batch")
    if any(out.iterdir()):
        raise ValueError("expected an empty output directory")
    paths, _ = acquire(mode, out)
    (out / "completed.json").write_text(json.dumps([p.name for p in paths]))


if __name__ == "__main__":
    if sys.argv[1:] == ["proxy"]:
        try:
            prepare_mihomo()
        except Exception as exc:
            raise SystemExit("subscription setup failed: " + type(exc).__name__) from None
    else:
        worker(sys.argv[1])

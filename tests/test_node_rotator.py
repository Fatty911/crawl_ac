"""Node rotator tests: rotation, runtime blacklist, stats persistence."""

from __future__ import annotations

import json
import sys
from pathlib import Path
import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from node_rotator import NodeRotator  # noqa: E402
from scripts.crawl_runtime import Budget


class _FakeController:
    def __init__(self, nodes):
        self.nodes = nodes
        self.selected = None
        self.put_calls = 0

    def get(self, *args, **kwargs):
        import json as _json
        class Resp:
            status_code = 200
            def json(self):
                return {"all": self._owner.nodes}
        resp = Resp()
        resp._owner = self
        return resp

    def put(self, url, json=None, timeout=None):
        self.put_calls += 1
        self.selected = json["name"]
        class Resp:
            status_code = 204
        return Resp()


class _FakeSession:
    def __init__(self, controller):
        self.controller = controller

    def get(self, url, timeout=None):
        return self.controller.get(url, timeout=timeout)

    def put(self, url, json=None, timeout=None):
        return self.controller.put(url, json=json, timeout=timeout)


def make_rotator(nodes, tmp_path):
    controller = _FakeController(nodes)
    rotator = NodeRotator(
        controller="http://127.0.0.1:9090",
        group="PROXY",
        blacklist_path=Path(tmp_path) / "blacklist.json",
        switch_interval=0,
        max_consecutive_failures=3,
    )
    rotator._session = _FakeSession(controller)
    rotator.discover_nodes()
    return rotator, controller


class TestRotation:
    def test_request_adapter_pins_proxy_and_rotates_without_hidden_retries(self, tmp_path, monkeypatch):
        rotator, controller = make_rotator(["n1", "n2"], tmp_path)
        session = requests.Session()
        monkeypatch.setenv("PROXY_ENABLED", "false")
        with pytest.raises(RuntimeError):
            rotator.bind_session(session, Budget(60))
        proxy = "http://127.0.0.1:7890"
        monkeypatch.setenv("PROXY_ENABLED", "true")
        monkeypatch.setenv("HTTP_PROXY", proxy)
        monkeypatch.setenv("HTTPS_PROXY", proxy)
        monkeypatch.setenv("NO_PROXY", "*")
        rotator.bind_session(session, Budget(10))
        seen = []

        def send(adapter, request, **options):
            assert options["proxies"] == {"http": proxy, "https": proxy}
            assert options["timeout"] <= 10 and adapter.max_retries.total == 0
            seen.append(controller.selected)
            response = requests.Response()
            response.status_code = 429 if len(seen) == 2 else 200
            response._content = b""
            return response

        monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
        session.get("https://item.jd.com/123.html", timeout=30)
        session.get("https://item.jd.com/124.html", timeout=30)
        with pytest.raises(RuntimeError):
            session.get("https://item.jd.com/125.html")
        assert seen == ["n1", "n2"]
        assert "n2" in rotator._runtime_blacklist

    def test_switch_failure_stops_before_outbound_request(self, tmp_path, monkeypatch):
        rotator, _ = make_rotator(["n1"], tmp_path)
        monkeypatch.setattr(rotator, "switch", lambda _: False)
        with pytest.raises(RuntimeError):
            rotator.rotate()
        assert rotator.paused

    def test_round_robin(self, tmp_path):
        rotator, _ = make_rotator(["n1", "n2", "n3"], tmp_path)
        assert rotator.next_node() == "n1"
        assert rotator.next_node() == "n2"
        assert rotator.next_node() == "n3"
        assert rotator.next_node() == "n1"  # wraps

    def test_switch_calls_controller(self, tmp_path):
        rotator, controller = make_rotator(["n1", "n2"], tmp_path)
        node = rotator.rotate()
        assert node == "n1"
        assert controller.selected == "n1"
        assert controller.put_calls == 1

    def test_blacklisted_node_skipped(self, tmp_path):
        rotator, _ = make_rotator(["n1", "n2"], tmp_path)
        rotator.mark_failure("n1", blocked=True)
        assert rotator.next_node() == "n2"
        assert rotator.next_node() == "n2"  # n1 stays blacklisted

    def test_full_blacklist_pauses_until_next_run(self, tmp_path):
        rotator, _ = make_rotator(["n1", "n2"], tmp_path)
        rotator.mark_failure("n1", blocked=True)
        rotator.mark_failure("n2", blocked=True)
        assert rotator.next_node() == ""
        assert rotator.paused
        next_run, _ = make_rotator(["n1", "n2"], tmp_path)
        assert next_run.rotate() == "n1"


class TestFailureTracking:
    def test_consecutive_failures_blacklist(self, tmp_path):
        rotator, _ = make_rotator(["n1", "n2"], tmp_path)
        rotator.mark_failure("n1")
        rotator.mark_failure("n1")
        rotator.mark_failure("n1")
        assert "n1" in rotator._runtime_blacklist

    def test_success_resets_counter(self, tmp_path):
        rotator, _ = make_rotator(["n1", "n2"], tmp_path)
        rotator.mark_failure("n1")
        rotator.mark_failure("n1")
        rotator.mark_success("n1")
        rotator.mark_failure("n1")
        assert "n1" not in rotator._runtime_blacklist

    def test_stats_persist(self, tmp_path):
        rotator, _ = make_rotator(["n1"], tmp_path)
        rotator.mark_success("n1")
        rotator.mark_failure("n1", blocked=True)
        rotator.save_stats()
        data = json.loads((Path(tmp_path) / "blacklist.json").read_text(encoding="utf-8"))
        assert data["nodes"]["n1"]["ok"] == 1
        assert data["nodes"]["n1"]["blocked"] == 1

    def test_stats_loaded_for_health_preference(self, tmp_path):
        (Path(tmp_path) / "blacklist.json").write_text(
            json.dumps({"nodes": {"n1": {"ok": 10, "fail": 0, "blocked": 0}}}),
            encoding="utf-8",
        )
        rotator, _ = make_rotator(["n1", "n2"], tmp_path)
        assert rotator._stats["n1"]["ok"] == 10

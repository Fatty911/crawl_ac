"""Offline contract checks. No Git command, network request or credential lookup."""
import hashlib
import json
from types import SimpleNamespace

import pytest

from scripts import publish_codeberg_pages as cb
from scripts.merge_data import identity_of, merge_group
from scripts.prepare_pages_payload import MANIFEST, build_manifest


TAG = "cnb-data-test"
BEFORE, AFTER = "a" * 40, "b" * 40


@pytest.fixture
def deployment(tmp_path, monkeypatch):
    site = tmp_path / "site"
    (site / "data").mkdir(parents=True)
    for name in ("index.html", "app.js", "styles.css"):
        (site / name).write_bytes(b"asset\n")
    (site / "data/filter_conditions.json").write_bytes(b"{}")
    row = {"model": "KFR-35GW/TEST1", "ac_type": "壁挂式", "brand": "海尔", "inverter": True,
           "apf": 5.3, "source": "JD", "source_url": "https://item.jd.com/1234567.html"}
    payload = {"items": [merge_group(identity_of(row), [row])], "count": 1, "generated_at": "2026-12-27"}
    (site / "data/latest.json").write_bytes(json.dumps(payload).encode())
    (site / MANIFEST).write_bytes(json.dumps(build_manifest(site)).encode())
    raw = (site / MANIFEST).read_bytes()
    release = {"tag_name": TAG, "assets": [
        {"name": "manifest.json", "state": "uploaded", "size": len(raw),
         "digest": "sha256:" + hashlib.sha256(raw).hexdigest()},
        {"name": "verified-site.zip", "state": "uploaded", "size": 500}]}
    state = SimpleNamespace(commands=[], old_tree="", head=BEFORE, remote=[BEFORE, AFTER], unchanged=False,
                            releases=[release, release], site=site, fail=False)
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.setenv(key, cb.PROXY)
    for key in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(key, "*")
    monkeypatch.setenv("PROXY_ENABLED", "true")
    monkeypatch.setenv("CODEBERG_TOKEN", "dummy-token")
    monkeypatch.setattr(cb, "GitHub", lambda *args: SimpleNamespace(headers={"Authorization": ""}))
    monkeypatch.setattr(cb, "controller", {"/configs": {"mode": "rule", "mixed-port": 7890},
                                         "/version": {"meta": True}, "/proxies/PROXY": {"now": "BALANCE"}}.__getitem__)

    def select(api, *, allow_legacy):
        assert not allow_legacy
        return state.releases.pop(0)

    def run(command, cwd, env, **kwargs):
        assert "dummy-token" not in str(command)
        assert "http.proxy=" + cb.PROXY in command and not env["no_proxy"]
        assert env["GIT_TERMINAL_PROMPT"] == "0" and env["https_proxy"] == cb.PROXY
        while command[1] == "-c":
            command = [command[0], *command[3:]]
        _, verb, *args = command
        state.commands.append(verb)
        if verb in ("clone", "push", "ls-remote") and "--get-url" not in args:
            assert cb.REMOTE in args and env["CODEBERG_TOKEN"] == "dummy-token"
            assert "dummy-token" not in (cwd.parent / "askpass").read_text()
        if verb == "clone":
            assert {"--depth=1", "--single-branch", "--no-checkout", "pages"} <= set(args)
        if verb == "commit":
            state.head = AFTER
        if verb == "push":
            assert args == [cb.REMOTE, "HEAD:refs/heads/pages"]
            if state.fail:
                return SimpleNamespace(returncode=1, stderr=b"dummy-token")
        value = ""
        if verb == "remote":
            value = cb.REMOTE
        if verb == "config":
            value = "fixture"
        if verb == "ls-remote":
            value = cb.REMOTE if "--get-url" in args else state.remote.pop(0) + "\t" + cb.REF
        if verb == "rev-parse":
            value = state.head if args == ["HEAD"] else "old-tree"
        if verb == "write-tree" and state.unchanged:
            value = "old-tree"
        if verb == "ls-tree":
            value = state.old_tree
            if state.head == AFTER or state.unchanged and "add" in state.commands:
                files = cb.snapshot(site)
                assert (cwd / ".domains").read_bytes() == b"ac3.jiucai.eu.org\n"
                for name, data in files.items():
                    assert (cwd / name).read_bytes() == data
                    oid = hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest()
                    value += f"100644 blob {oid}\t{name}\0"
        return SimpleNamespace(returncode=0, stdout=value.encode())

    monkeypatch.setattr(cb, "select_release", select)
    monkeypatch.setattr(cb.subprocess, "run", run)
    return state


def test_publish_checks_both_heads_and_uses_fast_forward(deployment):
    cb.publish(deployment.site, TAG)
    assert not deployment.releases and not deployment.remote
    assert deployment.commands[-3:] == ["ls-remote", "push", "ls-remote"]


def test_repeat_deployment_verifies_without_empty_commit(deployment):
    deployment.unchanged = True
    deployment.remote[1] = BEFORE
    cb.publish(deployment.site, TAG)
    assert not deployment.remote
    assert {"commit", "push"}.isdisjoint(deployment.commands)


def test_missing_token_prevents_clone(deployment, monkeypatch):
    monkeypatch.delenv("CODEBERG_TOKEN")
    with pytest.raises(ValueError, match="token"):
        cb.publish(deployment.site, TAG)
    assert not deployment.commands


@pytest.mark.parametrize("fault", ["proxy", "controller", "stale", "digest", "moved", "extra", "link"])
def test_preconditions_stop_push(deployment, monkeypatch, fault):
    if fault == "proxy":
        monkeypatch.setenv("HTTPS_PROXY", "http://localhost:3128")
    elif fault == "controller":
        monkeypatch.setattr(cb, "controller", lambda path: {})
    elif fault == "stale":
        deployment.releases[1] = dict(deployment.releases[1], tag_name="cnb-data-later")
    elif fault == "digest":
        deployment.releases[0]["assets"][0]["digest"] = "sha256:" + "0" * 64
    elif fault == "moved":
        deployment.remote[0] = "c" * 40
    else:
        deployment.old_tree = "120000 blob abc\tdata\0" if fault == "link" else "100644 blob abc\tother.html\0"
    with pytest.raises(ValueError):
        cb.publish(deployment.site, TAG)
    assert "push" not in deployment.commands


def test_readback_mismatch_fails(deployment):
    deployment.remote[1] = BEFORE
    with pytest.raises(ValueError, match="readback"):
        cb.publish(deployment.site, TAG)


def test_git_error_omits_credentials(deployment, capsys):
    deployment.fail = True
    with pytest.raises(RuntimeError) as raised:
        cb.publish(deployment.site, TAG)
    output = capsys.readouterr()
    assert "dummy-token" not in str(raised.value) + output.out + output.err

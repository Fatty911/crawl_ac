"""Execute the CNB push stage under a local, network-free Git double."""
import os
from pathlib import Path
import shutil
import subprocess

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[1]
TARGET = "a" * 40
OLD = "b" * 40
URL = "https://gitlab.com/xuerui911/crawl_ac.git"
REF = "refs/heads/main"
TOKEN = "fixture-private-value"
SH = shutil.which("sh") or r"C:\Program Files\Git\bin\sh.exe"


@pytest.fixture(scope="module")
def stages():
    workflow = yaml.safe_load((ROOT / ".cnb.yml").read_text(encoding="utf-8"))
    pipeline = workflow["main"]["push"][0]
    assert "GITLAB_TOKEN" not in pipeline.get("env", {})
    assert pipeline["imports"]
    steps = pipeline["stages"]
    return {step["name"]: step["script"] for step in steps}


def test_gitlab_transfer_follows_all_checks(stages, tmp_path):
    names = list(stages)
    assert names[-4:] == ["pytest", "语法校验", "治理校验", "推送代码到GitLab"]
    assert stages["pytest"].index("git rev-parse") < stages["pytest"].index("python -m pytest")
    assert "--force" not in stages[names[-1]]
    assert "git remote" not in stages[names[-1]]
    # Neither the second check nor a pipeline through tee can conceal a failure.
    mocks = '''git() { echo test-head; }
python() { [ "$1" = scripts/validate_syntax.py ] && return 0; return 7; }
'''
    for name in names[-4:-1]:
        result = subprocess.run([SH, "-c", mocks + stages[name]], cwd=tmp_path,
                                capture_output=True, timeout=15)
        assert result.returncode != 0


GIT_DOUBLE = r"""
export TMPDIR="$PWD"
sleep() { echo "$1" >> delays; }
git() {
  case "$1" in
    rev-parse)
      case "$2" in
        --verify) echo "$TARGET";;
        --is-shallow-repository) echo "$SHALLOW";;
        *) return 91;;
      esac
      return 0;;
    -c)
      [ "$2" = credential.helper= ] && [ "$3" = -c ] && [ "$4" = http.followRedirects=false ] || return 92
      [ "$GIT_TERMINAL_PROMPT" = 0 ] && [ -x "$GIT_ASKPASS" ] || return 93
      echo "$GIT_ASKPASS" > askpass-path
      [ "$("$GIT_ASKPASS" Username)" = oauth2 ] && [ "$("$GIT_ASKPASS" Password)" = "$GITLAB_TOKEN" ] || return 94
      shift 4;;
  esac
  echo "$*" >> calls
  case "$1" in
    ls-remote)
      printf '%s\n' "$GITLAB_TOKEN $REMOTE_ERROR" >&2
      if [ "$FAIL_ONCE" = 1 ] && [ ! -e transient ]; then
        touch transient
        printf '%s\n' "partial-output"
        return 128
      fi
      if [ -e pushed ]; then
        printf '%s\n' "$AFTER"
        return "$AFTER_RC"
      fi
      printf '%s\n' "$BEFORE"
      return "$BEFORE_RC";;
    fetch) return "$FETCH_RC";;
    merge-base) return "$ANCESTOR_RC";;
    push)
      # Guard against an error message containing an authentication string.
      echo "$GITLAB_TOKEN $REMOTE_ERROR" >&2
      echo "$GITLAB_TOKEN"
      touch pushed
      return "$PUSH_RC";;
    *) return 99;;
  esac
}
"""


def run_sync(tmp_path, stages, *, diagnostic=None, **changes):
    env = dict(os.environ, GITLAB_TOKEN=TOKEN, SHALLOW="false", TARGET=TARGET,
               BEFORE=f"{OLD}\t{REF}", AFTER=f"{TARGET}\t{REF}", GIT_ALLOW_PROTOCOL="file",
               BEFORE_RC="0", AFTER_RC="0", ANCESTOR_RC="0", PUSH_RC="0", FETCH_RC="0",
               REMOTE_ERROR="", FAIL_ONCE="0")
    env.update(changes)
    if env["GITLAB_TOKEN"] is None:
        del env["GITLAB_TOKEN"]
    (tmp_path / "_tested_head_.txt").write_text(TARGET + "\n", encoding="utf-8")
    result = subprocess.run([SH, "-c", GIT_DOUBLE + stages["推送代码到GitLab"]],
                            env=env, cwd=tmp_path, capture_output=True,
                            encoding="utf-8", errors="replace", timeout=15)
    status = (tmp_path / "_stage_context_.env").read_text().strip()
    calls = tmp_path / "calls"
    history = calls.read_text().splitlines() if calls.exists() else []
    log = result.stderr + result.stdout + status + str(history)
    assert TOKEN not in log
    for private in (env.get("GITLAB_TOKEN"), env["REMOTE_ERROR"]):
        if private:
            assert private not in log
    if diagnostic:
        assert diagnostic in log
    askpass = tmp_path / "askpass-path"
    if askpass.exists():
        assert not (tmp_path / Path(askpass.read_text().strip()).parent.name).exists()
    return result.returncode, status, history


READ = f"ls-remote --exit-code --refs {URL} {REF}"
CHECK = f"merge-base --is-ancestor {OLD} {TARGET}"
PUSH = f"push --no-follow-tags --no-recurse-submodules {URL} {TARGET}:{REF}"
FETCH = "fetch --no-tags --unshallow --no-recurse-submodules origin refs/heads/main"


@pytest.mark.parametrize("token", [None, "", "${GITLAB_TOKEN}"])
def test_gitlab_sync_no_token(tmp_path, stages, token):
    assert run_sync(tmp_path, stages, GITLAB_TOKEN=token, diagnostic="跳过 GitLab") == (
        0, "GITLAB_PUSH=skipped", [])


def test_gitlab_special_characters_stay_in_askpass(tmp_path, stages):
    token = 'a "quote" $HOME ${GITLAB_TOKEN} %s ! ; $(touch expanded)'
    assert run_sync(tmp_path, stages, GITLAB_TOKEN=token) == (
        0, "GITLAB_PUSH=done", [READ, CHECK, PUSH, READ])
    assert not (tmp_path / "expanded").exists()


@pytest.mark.parametrize("error,rc,expected", [
    ("HTTP Basic: Access denied", "128", "认证或权限失败"),
    ("The requested URL returned error: 403", "128", "认证或权限失败"),
    ("no match", "2", "远端 main 不存在"),
    ("server-private-message", "128", "Git 操作失败"),
])
def test_gitlab_sanitizes_diagnostics_without_retrying_permanent_failures(tmp_path, stages, error, rc, expected):
    assert run_sync(tmp_path, stages, REMOTE_ERROR=error, BEFORE_RC=rc, diagnostic=expected) == (
        1, "GITLAB_PUSH=failed", [READ])


def test_gitlab_empty_read_is_not_success(tmp_path, stages):
    assert run_sync(tmp_path, stages, BEFORE="", diagnostic="查询结果为空") == (
        1, "GITLAB_PUSH=failed", [READ])


def test_gitlab_transient_read_discards_partial_output(tmp_path, stages):
    assert run_sync(tmp_path, stages, REMOTE_ERROR="Failed to connect", FAIL_ONCE="1") == (
        0, "GITLAB_PUSH=done", [READ, READ, CHECK, PUSH, READ])
    assert (tmp_path / "delays").read_text().splitlines() == ["2"]


@pytest.mark.parametrize("overrides,commands", [
    ({"BEFORE_RC": "128"}, [READ] * 3),
    ({"AFTER_RC": "128"}, [READ, CHECK, PUSH] + [READ] * 3),
    ({"PUSH_RC": "128"}, [READ, CHECK, PUSH]),
])
def test_gitlab_transient_failure_is_bounded_and_writes_are_not_retried(tmp_path, stages, overrides, commands):
    assert run_sync(tmp_path, stages, REMOTE_ERROR="Connection reset by peer",
                    diagnostic="网络或服务暂不可用", **overrides) == (1, "GITLAB_PUSH=failed", commands)
    pauses = tmp_path / "delays"
    if "PUSH_RC" in overrides:
        assert not pauses.exists()
    else:
        assert pauses.read_text().splitlines() == ["2", "4"]


def test_gitlab_noop_when_equal(tmp_path, stages):
    assert run_sync(tmp_path, stages, BEFORE=f"{TARGET}\t{REF}") == (0, "GITLAB_PUSH=done", [READ])


@pytest.mark.parametrize("shallow", ["true", "false"])
def test_gitlab_fast_forward_and_exact_readback(tmp_path, stages, shallow):
    commands = [READ] + ([FETCH] if shallow == "true" else []) + [CHECK, PUSH, READ]
    assert run_sync(tmp_path, stages, SHALLOW=shallow) == (0, "GITLAB_PUSH=done", commands)


@pytest.mark.parametrize("changes,calls", [
    ({"TARGET": OLD}, []),
    ({"BEFORE": ""}, [READ]),
    ({"BEFORE_RC": "1"}, [READ]),
    ({"BEFORE": f"{OLD[:7]}\t{REF}"}, [READ]),
    ({"BEFORE": f"{OLD}\trefs/heads/other"}, [READ]),
    ({"BEFORE": f"{OLD}\t{REF}\n{TARGET}\t{REF}"}, [READ]),
    ({"ANCESTOR_RC": "1"}, [READ, CHECK]),
    ({"ANCESTOR_RC": "128"}, [READ, CHECK]),
    ({"SHALLOW": "true", "FETCH_RC": "1"}, [READ, FETCH]),
    ({"PUSH_RC": "1"}, [READ, CHECK, PUSH]),
    ({"AFTER": ""}, [READ, CHECK, PUSH, READ]),
    ({"AFTER_RC": "1"}, [READ, CHECK, PUSH, READ]),
    ({"AFTER": f"{OLD}\t{REF}"}, [READ, CHECK, PUSH, READ]),
])
def test_gitlab_failures_stop_the_job(tmp_path, stages, changes, calls):
    code, status, history = run_sync(tmp_path, stages, **changes)
    assert code != 0 and status == "GITLAB_PUSH=failed"
    assert history == calls

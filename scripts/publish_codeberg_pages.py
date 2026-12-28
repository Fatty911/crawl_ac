"""Fast-forward the existing Codeberg Pages branch from one verified GitHub release."""
import argparse
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

if __package__:
    from .download_verified_release import select_release, uploaded_assets, valid_tag
    from .prepare_pages_payload import MANIFEST, descriptor, validate_site
    from .publish_github_release import GitHub
else:
    from download_verified_release import select_release, uploaded_assets, valid_tag
    from prepare_pages_payload import MANIFEST, descriptor, validate_site
    from publish_github_release import GitHub


REMOTE = "https://codeberg.org/xuerui911/crawl-ac.git"
REF = "refs/heads/pages"
PROXY = "http://127.0.0.1:7890"


def controller(path):
    connection = http.client.HTTPConnection("127.0.0.1", 9090, timeout=5)
    try:
        connection.request("GET", path)
        response = connection.getresponse()
        if response.status != 200:
            raise RuntimeError("mihomo controller unavailable")
        return json.loads(response.read())
    finally:
        connection.close()


def require_proxy():
    if (os.getenv("PROXY_ENABLED") != "true" or
            any(os.getenv(k) != PROXY for k in ("HTTP_PROXY", "HTTPS_PROXY"))):
        raise ValueError("required Codeberg proxy unavailable")
    config = controller("/configs")
    node = controller("/proxies/PROXY").get("now")
    if (controller("/version").get("meta") is not True or config.get("mixed-port") != 7890
            or config.get("mode") != "rule" or not node or node in ("DIRECT", "REJECT", "PASS")):
        raise ValueError("invalid mihomo runtime")


def snapshot(site):
    if site.is_symlink() or site.absolute() != site.resolve():
        raise ValueError("unsafe site directory")
    manifest = validate_site(site)
    files = {}
    for name, expected in {**manifest["assets"], **manifest["controls"]}.items():
        data = (site / name).read_bytes()
        if descriptor(data) != expected:
            raise ValueError("site changed during validation")
        files[name] = data
    files[MANIFEST] = (site / MANIFEST).read_bytes()
    if json.loads(files[MANIFEST]) != manifest:
        raise ValueError("manifest changed during validation")
    files[".domains"] = b"ac3.jiucai.eu.org\n"
    return files


def check_latest(api, tag, manifest):
    release = select_release(api, allow_legacy=False)
    entry = uploaded_assets(release)["manifest.json"]
    if (release["tag_name"] != tag or entry["size"] != len(manifest)
            or entry.get("digest") != "sha256:" + hashlib.sha256(manifest).hexdigest()):
        raise ValueError("not the latest verified release manifest")


def git(cwd, *args, network=False):
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "SYSTEMROOT", "USERPROFILE", "TEMP", "TMP")}
    env.update(LC_ALL="C", GIT_TERMINAL_PROMPT="0", GIT_ALLOW_PROTOCOL="https",
               http_proxy=PROXY, https_proxy=PROXY, no_proxy="")
    if network:
        env.update(CODEBERG_TOKEN=os.environ["CODEBERG_TOKEN"], GIT_ASKPASS=str(cwd.parent / "askpass"))
    command = ["git", "-c", "http.version=HTTP/1.1", "-c", "http.proxy=" + PROXY, "-c", "remote.origin.proxy=" + PROXY,
               "-c", "http." + REMOTE + ".proxy=" + PROXY,
               "-c", "http." + REMOTE + ".followRedirects=false", "-c", "http." + REMOTE + ".sslVerify=true",
               "-c", "http.followRedirects=false", "-c", "credential.helper=",
               "-c", "core.autocrlf=false", *args]
    result = subprocess.run(command, cwd=cwd, env=env, capture_output=True, timeout=180)
    if result.returncode:
        raise RuntimeError(f"Codeberg git {args[0]} failed ({result.returncode})")
    return result.stdout.decode("utf-8").strip()


def remote_head(repo):
    line = git(repo, "ls-remote", "--exit-code", REMOTE, REF, network=True)
    if not re.fullmatch(r"[a-f0-9]{40}\trefs/heads/pages", line):
        raise ValueError("invalid remote pages branch")
    return line.split()[0]


def check_tree(repo, files, *, exact=False):
    seen = set()
    for entry in git(repo, "ls-tree", "-rz", "HEAD").split("\0"):
        if not entry:
            continue
        metadata, _, name = entry.partition("\t")
        if name not in files or not metadata.startswith(("100644 blob ", "100755 blob ")):
            raise ValueError("unsafe or unexpected Codeberg tree entry")
        seen.add(name)
        if exact:
            data = files[name]
            expected = hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest()
            if metadata.split()[2] != expected:
                raise ValueError("committed content differs from the verified archive")
    if exact and seen != files.keys():
        raise ValueError("incomplete Pages tree")


def publish(site, tag):
    if not valid_tag(tag) or not os.getenv("CODEBERG_TOKEN"):
        raise ValueError("invalid release tag or missing Codeberg token")
    files = snapshot(site)
    require_proxy()
    # urllib observes both casings and bypass lists, including inherited NO_PROXY.
    os.environ.update(http_proxy=PROXY, https_proxy=PROXY, NO_PROXY="", no_proxy="")
    token = os.getenv("GH_TOKEN") or os.getenv("GITHUB_TOKEN") or os.getenv("GITHUB_PAT")
    api = GitHub("Fatty911/crawl_ac", token or "")
    if not token:
        api.headers.pop("Authorization")
    check_latest(api, tag, files[MANIFEST])
    author = {k: git(Path.cwd(), "config", "--get", k) for k in ("user.name", "user.email")}
    if not all(author.values()):
        raise ValueError("missing approved Git identity")
    with tempfile.TemporaryDirectory(prefix="ac-pages-") as tmp:
        repo = Path(tmp).resolve() / "site"
        repo.mkdir()
        helper = repo.parent / "askpass"
        helper.write_text('''#!/bin/sh
case "$1" in
  Username*https://codeberg.org*) echo xuerui911 ;;
  Password*https://xuerui911@codeberg.org*) printf '%s' "$CODEBERG_TOKEN" ;;
  *) exit 1 ;;
esac
''', encoding="utf-8", newline="\n")
        helper.chmod(0o700)
        if git(repo, "ls-remote", "--get-url", REMOTE) != REMOTE:
            raise ValueError("unexpected Codeberg URL rewrite")
        git(repo, "clone", "--depth=1", "--single-branch", "--branch", "pages",
            "--no-tags", "--no-checkout", REMOTE, ".", network=True)
        if git(repo, "remote", "get-url", "--push", "--all", "origin") != REMOTE:
            raise ValueError("unexpected Codeberg push destination")
        before = git(repo, "rev-parse", "HEAD")
        # Validate the old tree before materializing anything, including Git symlinks.
        check_tree(repo, files)
        git(repo, "read-tree", "HEAD")
        for name, data in files.items():
            path = repo / name
            if path.resolve() != path or not path.is_relative_to(repo):
                raise ValueError("unsafe staging path")
            path.parent.mkdir(exist_ok=True)
            with path.open("xb") as handle:
                handle.write(data)
        for key, value in author.items():
            git(repo, "config", "--local", key, value)
        git(repo, "add", "--", *sorted(files))
        if git(repo, "write-tree") != git(repo, "rev-parse", "HEAD^{tree}"):
            git(repo, "commit", "-m", f"pages: publish verified {tag}")
        after = git(repo, "rev-parse", "HEAD")
        check_tree(repo, files, exact=True)
        require_proxy()
        if remote_head(repo) != before:
            raise ValueError("Codeberg advanced during staging")
        check_latest(api, tag, files[MANIFEST])
        if after != before:
            git(repo, "push", REMOTE, f"HEAD:{REF}", network=True)
        if remote_head(repo) != after:
            raise ValueError("Codeberg SHA readback failed")
        print(f"Codeberg {tag} verified at {after}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--site", type=Path, required=True)
    parser.add_argument("--tag", required=True)
    args = parser.parse_args()
    publish(args.site, args.tag)

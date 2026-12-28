"""Copy an existing current production release, independently of acquisition."""
import argparse
import os
from pathlib import Path
import subprocess

if __package__:
    from .download_verified_release import download_assets, select_release
    from .prepare_cnb_pages import prepare, verify
    from .prepare_pages_payload import MANIFEST, validate_site
    from .publish_codeberg_pages import check_latest
    from .publish_github_release import GitHub
else:
    from download_verified_release import download_assets, select_release
    from prepare_cnb_pages import prepare, verify
    from prepare_pages_payload import MANIFEST, validate_site
    from publish_codeberg_pages import check_latest
    from publish_github_release import GitHub

ROOT = Path("data/work/mirror")
RELEASE = ROOT / "release"
SITE = ROOT / "site"
MAIN = "https://ac.jiucai.eu.org"
TARGETS = {
    "cloudflare": ("https://ac2.jiucai.eu.org", "https://crawl-ac.pages.dev"),
    "codeberg": ("https://ac3.jiucai.eu.org",),
}


def api_client():
    token = os.getenv("GH_TOKEN") or os.getenv("GITHUB_TOKEN") or os.getenv("GITHUB_PAT")
    api = GitHub("Fatty911/crawl_ac", token or "")
    if not token:
        api.headers.pop("Authorization")
    return api


def confirm(api):
    tag = (RELEASE / "selected-release.txt").read_text(encoding="utf-8").strip()
    validate_site(SITE)
    check_latest(api, tag, (SITE / MANIFEST).read_bytes())
    return tag


def plan(api):
    ROOT.mkdir(parents=True, exist_ok=False)
    release = select_release(api, allow_legacy=False)
    download_assets(api, release, ["manifest.json", "verified-site.zip"], RELEASE)
    prepare(RELEASE / "verified-site.zip", RELEASE / "manifest.json", SITE)
    verify(SITE, MAIN, attempts=3, interval=5)
    tag = confirm(api)
    for platform, urls in TARGETS.items():
        needed = False
        for url in urls:
            try:
                verify(SITE, url, attempts=1)
            except (OSError, ValueError):
                needed = True
        if needed:
            (ROOT / platform).write_text(tag, encoding="utf-8")
        print(platform, "sync required" if needed else "verified", tag)


def deploy_cloudflare(api):
    if not (ROOT / "cloudflare").is_file():
        return
    env = {key: os.environ[key] for key in ("HOME", "PATH", "CLOUDFLARE_ACCOUNT_ID", "CLOUDFLARE_API_TOKEN")
           if key in os.environ}
    if not env.get("CLOUDFLARE_API_TOKEN"):
        raise ValueError("Cloudflare credentials unavailable")
    if (ROOT / "cloudflare").read_text(encoding="utf-8") != confirm(api):
        raise ValueError("superseded Cloudflare plan")
    env.update(CI="true", WRANGLER_SEND_METRICS="false")
    subprocess.run(["npx", "-y", "wrangler@latest", "pages", "deploy", str(SITE),
                    "--project-name", "crawl-ac", "--branch", "main", "--commit-dirty=true"],
                   check=True, timeout=360, env=env)
    confirm(api)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("step", choices=("plan", "cloudflare", "confirm"))
    args = parser.parse_args()
    operation = {"plan": plan, "cloudflare": deploy_cloudflare, "confirm": confirm}[args.step]
    operation(api_client())

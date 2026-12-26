"""Deploy the verified CNB archive without rebuilding or rewriting its payload."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path, PurePosixPath
import shutil
import stat
import time
import urllib.parse
import urllib.request
import zipfile

try:
    from scripts.prepare_pages_payload import MANIFEST, descriptor, validate_site
except ModuleNotFoundError:
    from prepare_pages_payload import MANIFEST, descriptor, validate_site


def safe_path(value):
    if not isinstance(value, str) or not value or "\\" in value:
        raise ValueError(f"invalid relative path: {value!r}")
    parsed = urllib.parse.urlsplit(value)
    decoded = urllib.parse.unquote(parsed.path)
    path = PurePosixPath(decoded)
    if parsed.scheme or parsed.netloc or path.is_absolute() or ":" in decoded:
        raise ValueError(f"non-local path: {value!r}")
    if "\\" in decoded or ".." in path.parts or not path.parts:
        raise ValueError(f"path traversal: {value!r}")
    return path


def file_references(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for child in value.values():
            yield from file_references(child)
    elif isinstance(value, list):
        for child in value:
            yield from file_references(child)
    else:
        raise ValueError("manifest files must contain relative path strings")


def prepare(archive, expected_manifest, site, *, baseline_only=False):
    site = Path(site)
    if site.exists():
        raise ValueError(f"destination must not exist: {site}")
    with zipfile.ZipFile(archive) as bundle:
        members = bundle.infolist()
        if len(members) > 256 or sum(m.file_size for m in members) > 128 * 1024 * 1024:
            raise ValueError("archive exceeds site limits")
        seen = set()
        for entry in members:
            path = safe_path(entry.filename)
            mode = entry.external_attr >> 16
            kind = stat.S_IFMT(mode)
            if kind not in (0, stat.S_IFREG, stat.S_IFDIR):
                raise ValueError(f"non-regular ZIP member: {entry.filename}")
            if path in seen:
                raise ValueError(f"duplicate ZIP member: {entry.filename}")
            seen.add(path)
        site.mkdir(parents=True)
        for entry in members:
            target = site.joinpath(*safe_path(entry.filename).parts)
            if entry.is_dir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with bundle.open(entry) as source, target.open("xb") as destination:
                    shutil.copyfileobj(source, destination)
    staged = site / "data" / "manifest.json"
    if staged.read_bytes() != Path(expected_manifest).read_bytes():
        raise ValueError("archive manifest differs from Release manifest asset")
    manifest = json.loads(staged.read_bytes())
    if not isinstance(manifest, dict):
        raise ValueError("manifest must be a JSON object")
    if not (site / "index.html").is_file():
        raise ValueError("site index.html is missing")
    files = manifest.get("files", {})
    inventory = isinstance(files, dict) and bool(files) and all(
        isinstance(metadata, dict) and "sha256" in metadata
        for metadata in files.values()
    )
    references = list(files) if inventory else list(file_references(files))
    if not references and not any(path.name != "manifest.json" for path in (site / "data").glob("*.json")):
        raise ValueError("manifest has no data files")
    for reference in references:
        target = site.joinpath(*safe_path(reference).parts)
        if not target.is_file():
            raise ValueError(f"manifest references missing file: {reference}")
        if inventory:
            if hashlib.sha256(target.read_bytes()).hexdigest() != files[reference]["sha256"]:
                raise ValueError(f"manifest checksum mismatch: {reference}")
    if not baseline_only or "assets" in manifest:
        validate_site(site, baseline_only=baseline_only)
    purpose = "baseline only" if baseline_only else "deployment"
    print(f"verified CNB {purpose}: {len(members)} archive members, {len(references)} references")


def site_url(url):
    # Pages currently reports the custom domain as HTTP. Never fetch plaintext
    # or relax validation for other sites.
    if url in ("http://ac.jiucai.eu.org", "http://ac.jiucai.eu.org/"):
        url = "https://ac.jiucai.eu.org/"
    parsed = urllib.parse.urlsplit(url)
    if (not parsed.hostname or parsed.username is not None or parsed.query or parsed.fragment
            or not (parsed.scheme == "https" or
                    (parsed.scheme == "http" and parsed.hostname in ("localhost", "127.0.0.1", "::1")))):
        raise ValueError("invalid Pages target URL")
    return url.rstrip("/") + "/"


# The custom domain's CDN inserts exactly one Cloudflare Insights script
# before </body> for some clients. Pin the complete tag (including SRI and
# attributes) observed on the deployed site. Any change requires fresh review.
INSIGHTS_SITE = "https://ac.jiucai.eu.org/"
INSIGHTS_SIZE = 366
INSIGHTS_SHA256 = "5e88f85592bc8ec366a6097e7bc7685e6b12fcdfc5cc6b6bcf31ff0431f00f87"


def verify_body(base, name, body, expected):
    """Verify the unmodified release bytes and, separately, the exact CDN addition."""
    if descriptor(body) == expected:
        return "exact"
    ending = b"\n</body>\n</html>\n"
    if (base == INSIGHTS_SITE and name == "index.html" and body.endswith(ending)
            and len(body) == expected["size"] + INSIGHTS_SIZE + 1):
        start = len(body) - len(ending) - INSIGHTS_SIZE
        tag = body[start:-len(ending)]
        original = body[:start] + ending[1:]
        if (start > 0 and body[start-1:start] == b"\n"
                and hashlib.sha256(tag).hexdigest() == INSIGHTS_SHA256
                and descriptor(original) == expected):
            return "exact + pinned Cloudflare Insights"
    raise ValueError(f"size or checksum mismatch: {name}")


def readback(base, name, expected, deadline):
    url = base + ("" if name == "index.html" else name)
    request = urllib.request.Request(
        url + "?cnb_verify=" + str(time.time_ns()),
        headers={"User-Agent": "Mozilla/5.0 CNB-Pages-Verification",
                 "Cache-Control": "no-cache", "Pragma": "no-cache", "Accept-Encoding": "identity"},
    )
    size, digest = 0, hashlib.sha256()
    inspect_html = base == INSIGHTS_SITE and name == "index.html" and expected["size"] < 256 * 1024
    limit = expected["size"] + (INSIGHTS_SIZE + 1 if inspect_html else 0)
    html = bytearray()
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("site readback deadline exceeded")
    with urllib.request.urlopen(request, timeout=min(20, remaining)) as response:
        if response.geturl().split("?")[0] != url:
            raise ValueError(f"unexpected redirect for {name}")
        while block := response.read(min(256 * 1024, limit + 1 - size)):
            if time.monotonic() > deadline:
                raise TimeoutError("site readback deadline exceeded")
            size += len(block)
            if size > limit:
                raise ValueError(f"oversized response: {name}")
            if inspect_html:
                html.extend(block)
            else:
                digest.update(block)
    if inspect_html:
        return verify_body(base, name, bytes(html), expected)
    if size != expected["size"] or digest.hexdigest() != expected["sha256"]:
        raise ValueError(f"size or checksum mismatch: {name}")
    return "exact"


def verify(site, page_url, attempts=12, interval=10):
    base = site_url(page_url)
    manifest = validate_site(site)
    expected = {MANIFEST: descriptor((Path(site) / MANIFEST).read_bytes()), **manifest["assets"]}
    error = "no attempts"
    deadline = time.monotonic() + 240
    for attempt in range(1, attempts + 1):
        try:
            modes = {name: readback(base, name, metadata, deadline) for name, metadata in expected.items()}
            return {"ok": True, "attempts": attempt, "verified": expected, "verification": modes}
        except Exception as exc:
            error = str(exc)
            print(f"{base} readback attempt {attempt}/{attempts}: {error}")
        if time.monotonic() + interval >= deadline:
            break
        if attempt < attempts:
            time.sleep(interval)
    raise ValueError(f"deployed site did not match verified CNB payload: {error}")


def verify_sites(site, urls):
    def check(url):
        try:
            return verify(site, url)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
    with ThreadPoolExecutor(max_workers=3) as workers:
        results = dict(zip(urls, workers.map(check, urls)))
    return {"ok": bool(results) and all(row["ok"] for row in results.values()), "sites": results}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--site", required=True)
    parser.add_argument("--archive")
    parser.add_argument("--manifest")
    parser.add_argument("--baseline-only", action="store_true")
    parser.add_argument("--verify-url", action="append")
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    if args.verify_url:
        result = verify_sites(args.site, args.verify_url)
        encoded = json.dumps(result, ensure_ascii=False, indent=2)
        if args.report:
            args.report.write_text(encoded, encoding="utf-8")
        print(encoded)
        if not result["ok"]:
            raise SystemExit(1)
    elif args.archive and args.manifest:
        prepare(args.archive, args.manifest, args.site, baseline_only=args.baseline_only)
    else:
        parser.error("provide --archive and --manifest, or --verify-url")


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Refresh shared R2 styles when the upstream bundled contents change."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path


STYLE_PATTERN = re.compile(r"^styles-(.+)-(?P<version>\d{2}\.\d{2}\.\d{4}-\d{2}-\d{2})\.zip$")
VERSION_FORMAT = "%d.%m.%Y-%H-%M"
BUNDLE_FORMAT_VERSION = 2


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--catalog-url", required=True)
    parser.add_argument("--styles-config", type=Path, required=True)
    parser.add_argument("--r2-public-base-url", required=True)
    parser.add_argument("--bucket", required=True)
    parser.add_argument("--endpoint-url", required=True)
    parser.add_argument("--build-script", type=Path, required=True)
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--removed-styles-output", type=Path)
    parser.add_argument("--refresh-upstream", action="store_true",
                        help="Publish a new style version only when upstream bundle contents change")
    parser.add_argument("--prune-duplicates", action="store_true")
    return parser.parse_args()


def asset_version(name: str) -> tuple[str, int] | None:
    match = STYLE_PATTERN.match(name)
    if not match:
        return None
    parsed = datetime.strptime(match.group("version"), VERSION_FORMAT).replace(tzinfo=timezone.utc)
    return match.group(1), int(parsed.timestamp() * 1000)


def load_configured_styles(config_path: Path) -> list[dict]:
    config = json.loads(config_path.read_text(encoding="utf-8"))
    if config.get("schemaVersion") != 1 or not isinstance(config.get("styles"), list):
        raise ValueError("The offline map style configuration has an unsupported format.")
    styles = config["styles"]
    ids = set()
    for style in styles:
        style_id = str(style.get("id") or "").strip()
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", style_id):
            raise ValueError(f"Invalid offline map style ID: {style_id or '(empty)'}.")
        if style_id in ids:
            raise ValueError(f"Duplicate offline map style ID: {style_id}.")
        ids.add(style_id)
        for key in ("styleSource", "fontsSource"):
            source = style.get(key)
            if not isinstance(source, dict) or not source.get("repository") or not source.get("branch"):
                raise ValueError(f"Style {style_id} must define {key}.repository and {key}.branch.")
        if not style.get("styleSource", {}).get("styleFile"):
            raise ValueError(f"Style {style_id} must define styleSource.styleFile.")
    return [style for style in styles if style.get("enabled", True)]


def source_refs(style: dict) -> dict[str, str]:
    style_source = style["styleSource"]
    fonts_source = style["fontsSource"]
    return {
        "style": f"{style_source['repository']}@{style_source['branch']}",
        "fonts": f"{fonts_source['repository']}@{fonts_source['branch']}",
    }


def style_config_hash(style: dict) -> str:
    build_config = {key: value for key, value in style.items() if key != "displayName"}
    build_config["bundleFormatVersion"] = BUNDLE_FORMAT_VERSION
    encoded = json.dumps(build_config, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def get_upstream_commits(style: dict) -> dict[str, str]:
    commits = {}
    github_token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    sources = {"style": style["styleSource"], "fonts": style["fontsSource"]}
    for source, source_config in sources.items():
        repository = str(source_config["repository"]).strip()
        branch = str(source_config["branch"]).strip()
        encoded_branch = urllib.parse.quote(branch, safe="")
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "Postie-Shared-Map-Styles",
        }
        if github_token:
            headers["Authorization"] = f"Bearer {github_token}"
        request = urllib.request.Request(
            f"https://api.github.com/repos/{repository}/commits/{encoded_branch}",
            headers=headers,
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            value = json.loads(response.read().decode("utf-8"))
        sha = str(value.get("sha") or "").strip()
        if not sha:
            raise RuntimeError(f"GitHub did not return the {branch} commit for {repository}.")
        commits[source] = sha
    return commits


def bundle_content_hash(archive_path: Path) -> str:
    digest = hashlib.sha256()
    with zipfile.ZipFile(archive_path) as archive:
        for name in sorted(item.filename for item in archive.infolist() if not item.is_dir()):
            path_bytes = name.encode("utf-8")
            content = archive.read(name)
            digest.update(len(path_bytes).to_bytes(4, "big"))
            digest.update(path_bytes)
            digest.update(len(content).to_bytes(8, "big"))
            digest.update(content)
    return "sha256:" + digest.hexdigest()


def run_aws(args: argparse.Namespace, *arguments: str) -> dict:
    result = subprocess.run([
        "aws", *arguments,
        "--endpoint-url", args.endpoint_url,
        "--region", "auto",
        "--output", "json",
    ], check=True, capture_output=True, text=True)
    return json.loads(result.stdout or "{}")


def list_objects(args: argparse.Namespace, prefix: str) -> list[dict]:
    result = run_aws(args, "s3api", "list-objects-v2", "--bucket", args.bucket,
                     "--prefix", prefix)
    return result.get("Contents", [])


def load_catalog(url: str) -> dict:
    request = urllib.request.Request(url, headers={"User-Agent": "Postie-Shared-Map-Styles"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            value = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return {"styles": {}}
        raise
    if value.get("schemaVersion") != 1:
        raise ValueError("The current R2 offline-map catalog has an unsupported format.")
    return value


def style_source_key(asset: dict, base_url: str) -> str | None:
    download_url = str(asset.get("downloadUrl") or "")
    parsed = urllib.parse.urlsplit(download_url)
    expected_host = urllib.parse.urlsplit(base_url).netloc
    if parsed.scheme != "https" or parsed.netloc != expected_host:
        return None
    return urllib.parse.unquote(parsed.path.lstrip("/"))


def add_candidate(candidates: dict[str, dict], candidate: dict) -> None:
    parsed = asset_version(str(candidate.get("name") or ""))
    if not parsed:
        return
    style_id, version = parsed
    candidate["style_id"] = style_id
    candidate["version"] = int(candidate.get("version") or version)
    previous = candidates.get(style_id)
    if (previous is None or candidate["version"] > previous["version"]
            or (candidate["version"] == previous["version"]
                and not previous.get("source_key") and candidate.get("source_key"))):
        candidates[style_id] = candidate


def catalog_candidates(catalog: dict, candidates: dict[str, dict], base_url: str) -> None:
    for style_id, asset in (catalog.get("styles") or {}).items():
        if not isinstance(asset, dict):
            continue
        candidate = dict(asset)
        candidate["style_id"] = style_id
        candidate["source_key"] = style_source_key(asset, base_url)
        add_candidate(candidates, candidate)


def object_candidates(objects: list[dict], candidates: dict[str, dict], prefix: str) -> None:
    for item in objects:
        key = str(item.get("Key") or "")
        name = key.rsplit("/", 1)[-1]
        parsed = asset_version(name)
        if not parsed:
            continue
        style_id, version = parsed
        candidate = {
            "style_id": style_id,
            "name": name,
            "source_key": key,
            "size": int(item.get("Size") or 0),
            "uploadedAt": str(item.get("LastModified") or ""),
            "version": version,
        }
        previous = candidates.get(style_id)
        if (previous is None or version > previous["version"]
                or (version == previous["version"]
                    and not previous.get("source_key") and candidate.get("source_key"))):
            candidates[style_id] = candidate


def copy_style(args: argparse.Namespace, source_key: str | None,
               target_key: str) -> dict:
    try:
        head = run_aws(args, "s3api", "head-object", "--bucket", args.bucket,
                       "--key", target_key)
    except subprocess.CalledProcessError:
        head = None
    if head is None:
        if not source_key:
            raise RuntimeError(f"No source object is available for shared style {target_key}.")
        if source_key != target_key:
            subprocess.run([
                "aws", "s3", "cp", f"s3://{args.bucket}/{source_key}",
                f"s3://{args.bucket}/{target_key}",
                "--endpoint-url", args.endpoint_url,
                "--region", "auto",
                "--cache-control", "public,max-age=31536000,immutable",
                "--only-show-errors",
            ], check=True)
        head = run_aws(args, "s3api", "head-object", "--bucket", args.bucket,
                       "--key", target_key)
    return head


def build_style(args: argparse.Namespace, style: dict,
                source_commits: dict[str, str] | None,
                previous: dict | None = None) -> dict:
    style_id = str(style["id"])
    args.work_dir.mkdir(parents=True, exist_ok=True)
    output = args.work_dir / f"{style_id}-style.zip"
    subprocess.run([
        sys.executable, str(args.build_script),
        "--config", str(args.styles_config),
        "--style-id", style_id,
        "--output", str(output),
    ], check=True)
    if not output.is_file() or output.stat().st_size == 0:
        raise RuntimeError("The shared map style builder produced an empty file.")

    digest = "sha256:" + hashlib.sha256(output.read_bytes()).hexdigest()
    content_hash = bundle_content_hash(output)
    config_hash = style_config_hash(style)
    previous_digest = previous.get("sha256") if previous else None
    previous_content_hash = previous.get("contentHash") if previous else None
    if previous and previous_digest and (previous_content_hash == content_hash
                                         or previous_digest == digest):
        unchanged = dict(previous)
        unchanged["contentHash"] = content_hash
        unchanged["configHash"] = config_hash
        if source_commits:
            unchanged["sourceCommits"] = source_commits
            unchanged["sourceRefs"] = source_refs(style)
        unchanged["displayName"] = style.get("displayName") or style_id
        return unchanged

    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    if previous:
        parsed_previous = asset_version(str(previous.get("name") or ""))
        if parsed_previous:
            previous_time = datetime.fromtimestamp(parsed_previous[1] / 1000, timezone.utc)
            if now <= previous_time:
                now = previous_time + timedelta(minutes=1)
    timestamp = now.strftime(VERSION_FORMAT)
    name = f"styles-{style_id}-{timestamp}.zip"
    target_key = f"styles/{style_id}/{timestamp}/{name}"
    subprocess.run([
        "aws", "s3", "cp", str(output), f"s3://{args.bucket}/{target_key}",
        "--endpoint-url", args.endpoint_url,
        "--region", "auto",
        "--cache-control", "public,max-age=31536000,immutable",
        "--only-show-errors",
    ], check=True)
    version = asset_version(name)
    if not version:
        raise RuntimeError(f"Could not determine the version for generated style asset {name}.")
    asset = {
        "name": name,
        "downloadUrl": f"{args.r2_public_base_url.rstrip('/')}/{target_key}",
        "size": output.stat().st_size,
        "sha256": digest,
        "contentHash": content_hash,
        "configHash": config_hash,
        "version": version[1],
        "uploadedAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }
    if source_commits:
        asset["sourceCommits"] = source_commits
        asset["sourceRefs"] = source_refs(style)
    asset["displayName"] = style.get("displayName") or style_id
    return {"style_id": style_id, **asset, "source_key": target_key}


def delete_objects(args: argparse.Namespace, keys: list[str]) -> None:
    for offset in range(0, len(keys), 1000):
        batch = keys[offset:offset + 1000]
        if not batch:
            continue
        run_aws(args, "s3api", "delete-objects", "--bucket", args.bucket,
                "--delete", json.dumps({"Objects": [{"Key": key} for key in batch], "Quiet": True}))


def main() -> None:
    args = parse_args()
    base_url = args.r2_public_base_url.strip().rstrip("/")
    if not base_url.startswith("https://"):
        raise ValueError("The R2 public base URL must use HTTPS.")

    catalog = load_catalog(args.catalog_url)
    configured_styles = load_configured_styles(args.styles_config)
    configured_by_id = {str(style["id"]): style for style in configured_styles}
    candidates: dict[str, dict] = {}
    catalog_candidates(catalog, candidates, base_url)
    legacy_release_objects = list_objects(args, "releases/")
    object_candidates(legacy_release_objects, candidates, "releases/")
    shared_objects = list_objects(args, "styles/")
    object_candidates(shared_objects, candidates, "styles/")
    previously_known_style_ids = set(candidates)

    configured_candidates = {}
    for style_id, style in configured_by_id.items():
        candidate = candidates.get(style_id)
        upstream_commits = get_upstream_commits(style) if args.refresh_upstream else None
        if candidate is None:
            candidate = build_style(args, style, upstream_commits)
        elif args.refresh_upstream:
            if (candidate.get("sourceCommits") == upstream_commits
                    and candidate.get("sourceRefs") == source_refs(style)
                    and candidate.get("configHash") == style_config_hash(style)
                    and candidate.get("sha256")):
                candidate = dict(candidate)
                candidate["displayName"] = style.get("displayName") or style_id
            else:
                candidate = build_style(args, style, upstream_commits, candidate)
        elif (not candidate.get("sha256")
              or candidate.get("configHash") != style_config_hash(style)):
            candidate = build_style(args, style, None, candidate)
        else:
            candidate = dict(candidate)
            candidate["displayName"] = style.get("displayName") or style_id
        configured_candidates[style_id] = candidate
    candidates = configured_candidates

    output_styles = {}
    kept_keys = set()
    for style_id, candidate in sorted(candidates.items()):
        name = str(candidate["name"])
        parsed = asset_version(name)
        if not parsed or parsed[0] != style_id:
            raise RuntimeError(f"Unsupported shared style asset name: {name}")
        match = STYLE_PATTERN.match(name)
        if not match:
            raise RuntimeError(f"Unsupported shared style asset name: {name}")
        timestamp = match.group("version")
        target_key = f"styles/{style_id}/{timestamp}/{name}"
        source_key = candidate.get("source_key")
        head = copy_style(args, source_key, target_key)
        kept_keys.add(target_key)
        old_digest = candidate.get("sha256")
        output_styles[style_id] = {
            "name": name,
            "downloadUrl": f"{base_url}/{target_key}",
            "size": int(candidate.get("size") or head.get("ContentLength") or 0),
            "sha256": old_digest,
            "version": parsed[1],
            "uploadedAt": candidate.get("uploadedAt") or str(head.get("LastModified") or ""),
        }
        if isinstance(candidate.get("sourceCommits"), dict):
            output_styles[style_id]["sourceCommits"] = candidate["sourceCommits"]
        if isinstance(candidate.get("contentHash"), str):
            output_styles[style_id]["contentHash"] = candidate["contentHash"]
        if isinstance(candidate.get("configHash"), str):
            output_styles[style_id]["configHash"] = candidate["configHash"]
        output_styles[style_id]["displayName"] = candidate.get("displayName") or style_id
        if isinstance(candidate.get("sourceRefs"), dict):
            output_styles[style_id]["sourceRefs"] = candidate["sourceRefs"]
        print(f"Shared style ready: {style_id}/{timestamp}/{name}", flush=True)

    configured_ids = set(configured_by_id)
    removed_style_ids = sorted(previously_known_style_ids - configured_ids)
    if args.removed_styles_output:
        args.removed_styles_output.parent.mkdir(parents=True, exist_ok=True)
        args.removed_styles_output.write_text(json.dumps(removed_style_ids) + "\n",
                                              encoding="utf-8")
    stale_style_keys = []
    for item in legacy_release_objects + shared_objects:
        key = str(item.get("Key") or "")
        name = key.rsplit("/", 1)[-1]
        parsed = asset_version(name)
        if key not in kept_keys and parsed and parsed[0] in configured_ids:
            stale_style_keys.append(key)
    if args.prune_duplicates:
        delete_objects(args, stale_style_keys)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(output_styles, indent=2, sort_keys=True) + "\n",
                           encoding="utf-8")
    action = "Removed" if args.prune_duplicates else "Found"
    print(f"Prepared {len(output_styles)} shared style(s); {action.lower()} "
          f"{len(stale_style_keys)} duplicate R2 object(s).", flush=True)


if __name__ == "__main__":
    main()

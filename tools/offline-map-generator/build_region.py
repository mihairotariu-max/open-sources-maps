#!/usr/bin/env python3
"""Build the three regional offline-map assets for one Geofabrik region."""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse


VALHALLA_IMAGE = "ghcr.io/valhalla/valhalla:3.9.1"
PLANETILER_JAR_URL = (
    "https://github.com/onthegomap/planetiler/releases/download/"
    "v0.10.2/planetiler.jar"
)
SCRIPT_DIR = Path(__file__).resolve().parent
REGION_RULES_PATH = Path.cwd() / "offline-map-region-rules.json"
DOWNLOAD_CHUNK_SIZE = 4 * 1024 * 1024
DOWNLOAD_LOG_INTERVAL = 256 * 1024 * 1024
DOWNLOAD_MAX_ATTEMPTS = 5


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--region-id", required=True)
    parser.add_argument("--pbf-url", required=True)
    parser.add_argument("--source-updated-at", required=True)
    parser.add_argument("--output-root", type=Path, default=Path("output"))
    parser.add_argument("--work-root", type=Path, default=Path("work"))
    return parser.parse_args()


def format_bytes(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{size} B"


def log_asset(path: Path) -> None:
    print(f"Asset: {path.name} ({format_bytes(path.stat().st_size)})", flush=True)


def run_step(label: str, command: list[str]) -> None:
    started_at = time.monotonic()
    print(f"::group::{label}", flush=True)
    print(f"Starting: {label}", flush=True)
    try:
        subprocess.run(command, check=True)
    except Exception as error:
        print(f"::error title={label}::{error}", flush=True)
        raise
    else:
        elapsed = time.monotonic() - started_at
        print(f"Completed: {label} in {elapsed:.1f} seconds", flush=True)
    finally:
        print("::endgroup::", flush=True)


def download(url: str, destination: Path) -> None:
    request = urllib.request.Request(url, headers={"User-Agent": "Postie-Offline-Map-Builder"})
    destination.parent.mkdir(parents=True, exist_ok=True)
    print(f"Starting download: {url}", flush=True)
    for attempt in range(1, DOWNLOAD_MAX_ATTEMPTS + 1):
        started_at = time.monotonic()
        digest = hashlib.sha256()
        downloaded = 0
        next_log_at = DOWNLOAD_LOG_INTERVAL
        try:
            with urllib.request.urlopen(request, timeout=60) as response, destination.open("wb") as output:
                content_length = response.headers.get("Content-Length")
                expected = int(content_length) if content_length and content_length.isdigit() else 0
                if expected:
                    print(f"Expected download size: {format_bytes(expected)}", flush=True)
                while True:
                    chunk = response.read(DOWNLOAD_CHUNK_SIZE)
                    if not chunk:
                        break
                    output.write(chunk)
                    digest.update(chunk)
                    downloaded += len(chunk)
                    if downloaded >= next_log_at:
                        if expected:
                            percent = min(100, downloaded * 100 // expected)
                            print(f"Download progress: {format_bytes(downloaded)} / "
                                  f"{format_bytes(expected)} ({percent}%)", flush=True)
                        else:
                            print(f"Download progress: {format_bytes(downloaded)}", flush=True)
                        next_log_at = downloaded + DOWNLOAD_LOG_INTERVAL
            if not destination.is_file() or destination.stat().st_size == 0:
                raise RuntimeError(f"The download was empty: {url}")
            elapsed = time.monotonic() - started_at
            print(f"Download complete: {destination.name}; {format_bytes(downloaded)}; "
                  f"SHA-256 {digest.hexdigest()}; {elapsed:.1f} seconds", flush=True)
            return
        except (urllib.error.URLError, TimeoutError, ConnectionError, http.client.IncompleteRead) as error:
            destination.unlink(missing_ok=True)
            if isinstance(error, urllib.error.HTTPError) and error.code not in {408, 429, 500, 502, 503, 504}:
                raise
            if attempt == DOWNLOAD_MAX_ATTEMPTS:
                raise RuntimeError(
                    f"Download failed after {DOWNLOAD_MAX_ATTEMPTS} attempts: {url}"
                ) from error
            delay = min(60, 5 * (2 ** (attempt - 1)))
            print(f"Download attempt {attempt}/{DOWNLOAD_MAX_ATTEMPTS} failed: {error}. "
                  f"Retrying in {delay} seconds.", flush=True)
            time.sleep(delay)


def ensure_planetiler(work_root: Path) -> Path:
    cached = work_root / "planetiler" / "planetiler.jar"
    if cached.is_file():
        print(f"Using cached Planetiler JAR: {cached}", flush=True)
        return cached
    download(PLANETILER_JAR_URL, cached)
    return cached


def get_region_clip_rule(region_id: str) -> dict | None:
    if not REGION_RULES_PATH.is_file():
        print(f"No region rules file found at {REGION_RULES_PATH}; using the full source PBF.", flush=True)
        return None
    rules = json.loads(REGION_RULES_PATH.read_text(encoding="utf-8"))
    if rules.get("schemaVersion") != 1 or not isinstance(rules.get("sources"), list):
        raise RuntimeError("The offline-map-region-rules.json file has an unsupported format.")
    for source in rules["sources"]:
        for region in source.get("keepRegions", []):
            if str(region.get("regionId", "")).strip().lower() == region_id:
                result = dict(region)
                result["sourceName"] = source.get("name") or source.get("id") or "configured source"
                return result
    print(f"No clipping rule configured for {region_id}; using the full source PBF.", flush=True)
    return None


def extract_configured_region(pbf: Path, region: str, work_root: Path,
                              rule: dict | None) -> Path:
    if not rule:
        return pbf
    relation_id = rule.get("boundaryRelationId")
    boundary_url = rule.get("boundaryUrl")
    if not boundary_url and relation_id:
        boundary_url = f"https://polygons.openstreetmap.fr/get_poly.py?id={int(relation_id)}"
    if not boundary_url:
        print(f"Rule for {region} has no boundary; retaining the full source PBF.", flush=True)
        return pbf

    boundary_file = work_root / "boundaries" / f"{region}.poly"
    print(f"Applying configured region rule: {rule.get('name') or region} from {rule['sourceName']}.", flush=True)
    download(boundary_url, boundary_file)
    boundary_text = boundary_file.read_text(encoding="utf-8", errors="replace").strip()
    if not boundary_text or not boundary_text.endswith("END"):
        raise RuntimeError(f"The boundary download for {region} is not a valid .poly file.")

    clipped_pbf = pbf.with_name(f"{region}.clipped.osm.pbf")
    run_step(f"Extract {rule.get('name') or region} from the source PBF", [
        "osmium", "extract", "--polygon", str(boundary_file),
        "--strategy=complete_ways", "--output", str(clipped_pbf), str(pbf),
    ])
    if not clipped_pbf.is_file() or clipped_pbf.stat().st_size == 0:
        raise RuntimeError(f"Osmium did not produce a non-empty PBF for {region}.")
    print(f"Region extraction complete: {format_bytes(clipped_pbf.stat().st_size)} retained for {region}.", flush=True)
    return clipped_pbf


def build_routing_graph(pbf: Path, region: str, timestamp: str, work_root: Path,
                        output_dir: Path) -> Path:
    region_work = (work_root / "valhalla" / f"{region}-{timestamp}").resolve()
    region_work.mkdir(parents=True, exist_ok=True)
    pbf = pbf.resolve()
    script = (
        "set -euo pipefail; "
        "mkdir -p /data/valhalla_tiles; "
        "valhalla_build_config --mjolnir-tile-dir /data/valhalla_tiles "
        "--mjolnir-tile-extract /data/valhalla_tiles.tar "
        "--mjolnir-timezone /data/valhalla_tiles/timezones.sqlite "
        "--mjolnir-admin /data/valhalla_tiles/admins.sqlite "
        "--mjolnir-concurrency 2 > /data/valhalla.json; "
        "valhalla_build_timezones > /data/valhalla_tiles/timezones.sqlite; "
        "valhalla_build_admins -c /data/valhalla.json /input.osm.pbf; "
        "valhalla_build_tiles -c /data/valhalla.json /input.osm.pbf; "
        "valhalla_build_extract -c /data/valhalla.json"
    )
    run_step("Build routing graph with Valhalla", [
        "docker", "run", "--rm",
        "-v", f"{region_work}:/data",
        "-v", f"{pbf}:/input.osm.pbf:ro",
        "-w", "/data", VALHALLA_IMAGE, "bash", "-lc", script,
    ])
    archive = region_work / "valhalla_tiles.tar"
    if not archive.is_file() or archive.stat().st_size == 0:
        raise RuntimeError("Valhalla finished without creating a routing archive.")
    destination = output_dir / f"routing-{region}-{timestamp}.tar"
    shutil.copy2(archive, destination)
    log_asset(destination)
    return destination


def main() -> None:
    args = parse_args()
    region = args.region_id.strip().lower()
    if not re.fullmatch(r"[a-z0-9._-]+", region):
        raise ValueError("The region ID contains unsupported characters.")
    parsed_url = urlparse(args.pbf_url)
    if parsed_url.scheme != "https":
        raise ValueError("The source PBF URL must use HTTPS.")
    if not parsed_url.path.lower().endswith((".pbf", ".osm.pbf")):
        raise ValueError("The source URL must point to a PBF file.")

    timestamp = datetime.now(timezone.utc).strftime("%d.%m.%Y-%H-%M")
    output_dir = (args.output_root / timestamp).resolve()
    work_root = args.work_root.resolve()
    output_dir.mkdir(parents=True, exist_ok=False)
    work_root.mkdir(parents=True, exist_ok=True)
    pbf = work_root / "input" / f"{region}.osm.pbf"
    print(f"Region: {region}", flush=True)
    print(f"PBF source URL: {args.pbf_url}", flush=True)
    print(f"Upstream source timestamp: {args.source_updated_at}", flush=True)
    print(f"UTC generation timestamp: {timestamp}", flush=True)
    print(f"Output directory: {output_dir}", flush=True)
    print(f"Working directory: {work_root}", flush=True)
    print(f"Downloading source PBF for {region}.", flush=True)
    download(args.pbf_url, pbf)
    clip_rule = get_region_clip_rule(region)
    pbf = extract_configured_region(pbf, region, work_root, clip_rule)

    print("Preparing Planetiler executable.", flush=True)
    planetiler = ensure_planetiler(work_root)
    map_asset = output_dir / f"maps-{region}-{timestamp}.pmtiles"
    run_step("Generate visual map tiles with Planetiler", [
        "java", "-jar", str(planetiler), f"--osm-path={pbf}", f"--output={map_asset}",
        "--download", "--mmap-temp=false",
    ])
    log_asset(map_asset)

    print("Generating routing graph with Valhalla.", flush=True)
    routing_asset = build_routing_graph(pbf, region, timestamp, work_root, output_dir)
    address_asset = output_dir / f"address_search_offline-{region}-{timestamp}.sqlite"
    run_step("Generate offline address-search index", [
        sys.executable, str(SCRIPT_DIR / "build_address_index.py"),
        "--input", str(pbf), "--output", str(address_asset),
    ])
    log_asset(address_asset)
    assets = [map_asset, routing_asset, address_asset]
    print("Validating generated release assets.", flush=True)
    missing = [str(asset) for asset in assets if not asset.is_file() or asset.stat().st_size == 0]
    if missing:
        raise RuntimeError("The builder did not produce all release files: " + ", ".join(missing))
    oversized = [asset.name for asset in assets if asset.stat().st_size >= 2_000_000_000]
    if oversized:
        raise RuntimeError("GitHub Release assets must be under 2 GB: " + ", ".join(oversized))
    print(f"Validation successful: all {len(assets)} assets are present, non-empty, "
          "and under 2 GB each.", flush=True)
    for asset in assets:
        log_asset(asset)

    github_output = os.environ.get("GITHUB_OUTPUT")
    release_tag = f"offline-maps-{region}-{timestamp}"
    if github_output:
        with open(github_output, "a", encoding="utf-8") as output:
            output.write(f"asset_dir={output_dir}\n")
            output.write(f"timestamp={timestamp}\n")
            output.write(f"tag={release_tag}\n")
    print(f"Release tag: {release_tag}", flush=True)
    print(f"Generated all assets in {output_dir}", flush=True)


if __name__ == "__main__":
    main()

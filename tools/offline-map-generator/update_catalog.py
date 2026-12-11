#!/usr/bin/env python3
"""Update the GitHub catalog and the R2-only catalog for a new map release."""

from __future__ import annotations

import argparse
import json
import re
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote


TIMESTAMP_PATTERN = re.compile(r"-(\d{2}\.\d{2}\.\d{4}-\d{2}-\d{2})(?=\.[^.]+$)")
STYLE_PATTERN = re.compile(r"^styles-(.+)-\d{2}\.\d{2}\.\d{4}-\d{2}-\d{2}\.zip$")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--catalog", type=Path, required=True, help="GitHub branch catalog to preserve and update")
    parser.add_argument("--release-json", type=Path, help="One GitHub release JSON document")
    parser.add_argument("--region-id")
    parser.add_argument("--source-updated-at")
    parser.add_argument("--batch-json", type=Path, help="JSON array containing region/source/release objects")
    parser.add_argument("--regions-config", type=Path,
                        help="User-maintained list of map regions allowed in the catalogs")
    parser.add_argument("--shared-style-json", type=Path,
                        help="JSON object containing the shared styles and their R2 URLs")
    parser.add_argument("--styles-only", action="store_true",
                        help="Publish shared style changes without requiring a map release")
    parser.add_argument("--r2-public-base-url", required=True)
    parser.add_argument("--r2-catalog-url", required=True)
    parser.add_argument("--r2-catalog-output", type=Path, required=True)
    return parser.parse_args()


def empty_catalog() -> dict:
    return {"schemaVersion": 1, "updatedAt": None, "regions": {}, "styles": {}}


def load_catalog(path: Path) -> dict:
    if not path.is_file():
        return empty_catalog()
    catalog = json.loads(path.read_text(encoding="utf-8"))
    if catalog.get("schemaVersion") != 1:
        raise ValueError(f"Unsupported offline-map catalog schema version in {path}.")
    catalog.setdefault("regions", {})
    catalog.setdefault("styles", {})
    return catalog


def load_r2_catalog(url: str) -> dict:
    request = urllib.request.Request(url, headers={"User-Agent": "Postie-R2-Map-Catalog-Updater"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            catalog = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        if error.code == 404:
            print("No R2 catalog exists yet; starting the R2 catalog with this new release.", flush=True)
            return empty_catalog()
        raise RuntimeError(f"Could not fetch the current R2 catalog (HTTP {error.code}).") from error
    if catalog.get("schemaVersion") != 1:
        raise ValueError("Unsupported offline-map catalog schema version in R2.")
    catalog.setdefault("regions", {})
    catalog.setdefault("styles", {})
    return catalog


def retain_r2_assets(catalog: dict, base_url: str) -> None:
    """Keep only assets using the region/version folder layout in the R2 catalog."""
    prefix = f"{base_url}/"

    def uses_region_version_path(asset: object) -> bool:
        if not isinstance(asset, dict):
            return False
        url = str(asset.get("downloadUrl") or "")
        if not url.startswith(prefix):
            return False
        object_parts = url[len(prefix):].split("/")
        if len(object_parts) != 4 or object_parts[0] != "releases":
            return False
        try:
            datetime.strptime(object_parts[2], "%d.%m.%Y-%H-%M")
        except ValueError:
            return False
        return bool(object_parts[1] and object_parts[3])

    for region_id, region in list(catalog["regions"].items()):
        assets = region.get("assets") or {}
        region["assets"] = {
            name: asset for name, asset in assets.items()
            if uses_region_version_path(asset)
            and f"/releases/{quote(region_id, safe='')}/" in str(asset.get("downloadUrl") or "")
        }
        if not region["assets"].get("map") or not region["assets"].get("routing"):
            del catalog["regions"][region_id]
    retained_styles = {}
    for style_id, asset in catalog["styles"].items():
        if not isinstance(asset, dict):
            continue
        url = str(asset.get("downloadUrl") or "")
        if not url.startswith(prefix):
            continue
        object_parts = url[len(prefix):].split("/")
        if len(object_parts) != 4 or object_parts[0] != "styles" or object_parts[1] != style_id:
            continue
        try:
            datetime.strptime(object_parts[2], "%d.%m.%Y-%H-%M")
        except ValueError:
            continue
        if STYLE_PATTERN.match(object_parts[3]):
            retained_styles[style_id] = asset
    catalog["styles"] = retained_styles


def asset_version(name: str) -> int:
    match = TIMESTAMP_PATTERN.search(name)
    if not match:
        return 0
    parsed = datetime.strptime(match.group(1), "%d.%m.%Y-%H-%M")
    return int(parsed.replace(tzinfo=timezone.utc).timestamp() * 1000)


def make_asset(asset: dict[str, object], base_url: str, region_id: str) -> dict[str, object]:
    name = str(asset["name"])
    timestamp_match = TIMESTAMP_PATTERN.search(name)
    if not timestamp_match:
        raise ValueError(f"Generated asset has no timestamp suffix: {name}")
    version_suffix = timestamp_match.group(1)
    digest = asset.get("digest")
    return {
        "name": name,
        "downloadUrl": f"{base_url}/releases/{quote(region_id, safe='')}/{quote(version_suffix, safe='')}/{quote(name, safe='')}",
        "size": int(asset.get("size") or 0),
        "sha256": digest if isinstance(digest, str) and digest.startswith("sha256:") else None,
        "version": asset_version(name),
        "uploadedAt": asset.get("updated_at") or asset.get("created_at"),
    }


def apply_release(catalog: dict, region_id: str, release_tag: str, release_url: str,
                  source_updated_at: str, assets: list[dict[str, object]], published_at: str,
                  region_name: str | None = None) -> None:
    region_assets: dict[str, dict[str, object]] = {}
    style_assets: list[tuple[str, dict[str, object]]] = []
    for asset in assets:
        name = str(asset["name"])
        if name.startswith(f"maps-{region_id}-") and name.endswith(".pmtiles"):
            region_assets["map"] = asset
        elif name.startswith(f"routing-{region_id}-") and name.endswith(".tar"):
            region_assets["routing"] = asset
        elif name.startswith(f"address_search_offline-{region_id}-") and name.endswith(".sqlite"):
            region_assets["addressSearch"] = asset
        else:
            style_match = STYLE_PATTERN.match(name)
            if style_match:
                style_assets.append((style_match.group(1), asset))

    if set(region_assets) != {"map", "routing", "addressSearch"}:
        raise RuntimeError(f"Release {release_tag} does not contain all three regional package assets.")

    catalog["regions"][region_id] = {
        "regionId": region_id,
        "name": region_name or region_id,
        "sourceUpdatedAt": source_updated_at,
        "updatedAt": published_at,
        "releaseTag": release_tag,
        "releaseUrl": release_url,
        "assets": region_assets,
    }
    for style_id, style_asset in style_assets:
        previous = catalog["styles"].get(style_id)
        if previous is None or int(style_asset["version"]) >= int(previous.get("version", 0)):
            catalog["styles"][style_id] = style_asset
    catalog["updatedAt"] = published_at


def write_catalog(path: Path, catalog: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(catalog, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    temporary.replace(path)


def set_shared_styles(catalog: dict, shared_styles: dict) -> bool:
    before = json.dumps(catalog.get("styles", {}), sort_keys=True, separators=(",", ":"))
    catalog["styles"] = shared_styles
    changed = before != json.dumps(shared_styles, sort_keys=True, separators=(",", ":"))
    if changed:
        catalog["updatedAt"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    return changed


def configured_region_ids(config_path: Path) -> set[str]:
    config = json.loads(config_path.read_text(encoding="utf-8"))
    if config.get("schemaVersion") != 1 or not isinstance(config.get("sources"), list):
        raise ValueError("The offline map region configuration has an unsupported format.")
    region_ids = set()
    for source in config["sources"]:
        keep_regions = source.get("keepRegions") or []
        targets = keep_regions or [{
            "regionId": source.get("regionId") or source.get("id") or source.get("geofabrikRegionId"),
        }]
        for target in targets:
            region_id = str(target.get("regionId") or "").strip().lower()
            if not region_id:
                raise ValueError("Every configured map source must resolve to a region ID.")
            if region_id in region_ids:
                raise ValueError(f"Duplicate configured map region ID: {region_id}.")
            region_ids.add(region_id)
    return region_ids


def retain_configured_regions(catalog: dict, region_ids: set[str]) -> bool:
    previous_regions = catalog.get("regions", {})
    retained_regions = {region_id: region for region_id, region in previous_regions.items()
                        if region_id in region_ids}
    changed = retained_regions.keys() != previous_regions.keys()
    catalog["regions"] = retained_regions
    return changed


def main() -> None:
    args = parse_args()
    base_url = args.r2_public_base_url.strip().rstrip("/")
    if not base_url.startswith("https://"):
        raise ValueError("The R2 public base URL must use HTTPS.")

    if args.styles_only:
        if args.batch_json or args.release_json or args.region_id or args.source_updated_at:
            raise ValueError("Style-only mode cannot include map release arguments.")
        if not args.shared_style_json:
            raise ValueError("Style-only mode requires --shared-style-json.")
        updates = []
    elif args.batch_json:
        if args.release_json or args.region_id or args.source_updated_at:
            raise ValueError("Use either --batch-json or the single-release arguments, not both.")
        updates = json.loads(args.batch_json.read_text(encoding="utf-8"))
        if not isinstance(updates, list) or not updates:
            raise ValueError("The batch JSON must contain a non-empty array of map releases.")
    else:
        if not args.release_json or not args.region_id or not args.source_updated_at:
            raise ValueError("Single-release mode requires --release-json, --region-id, and --source-updated-at.")
        updates = [{
            "region_id": args.region_id,
            "region_name": None,
            "source_updated_at": args.source_updated_at,
            "release": json.loads(args.release_json.read_text(encoding="utf-8")),
        }]

    github_catalog = load_catalog(args.catalog)
    r2_catalog = load_r2_catalog(args.r2_catalog_url)
    retain_r2_assets(r2_catalog, base_url)
    if args.regions_config:
        configured_ids = configured_region_ids(args.regions_config)
        github_regions_changed = retain_configured_regions(github_catalog, configured_ids)
        r2_regions_changed = retain_configured_regions(r2_catalog, configured_ids)
        if github_regions_changed or r2_regions_changed:
            updated_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            github_catalog["updatedAt"] = updated_at
            r2_catalog["updatedAt"] = updated_at

    for update in updates:
        region_id = str(update.get("region_id") or "").strip()
        source_updated_at = str(update.get("source_updated_at") or "").strip()
        region_name = str(update.get("region_name") or "").strip() or None
        release = update.get("release")
        if not region_id or not source_updated_at or not isinstance(release, dict):
            raise ValueError("Each batch entry must include region_id, source_updated_at, and a release object.")
        release_tag = str(release.get("tag_name") or "")
        release_url = str(release.get("html_url") or "")
        if not release_tag or not release_url:
            raise ValueError("The GitHub release JSON must include tag_name and html_url.")
        assets = [make_asset(asset, base_url, region_id) for asset in release.get("assets", [])]
        published_at = max((str(asset.get("uploadedAt") or "") for asset in assets), default="") or \
            datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        apply_release(github_catalog, region_id, release_tag, release_url,
                      source_updated_at, assets, published_at, region_name)
        apply_release(r2_catalog, region_id, release_tag, release_url,
                      source_updated_at, assets, published_at, region_name)

    if args.shared_style_json:
        shared_styles = json.loads(args.shared_style_json.read_text(encoding="utf-8"))
        if not isinstance(shared_styles, dict):
            raise ValueError("The shared style manifest must be a JSON object.")
        if args.styles_only:
            set_shared_styles(github_catalog, shared_styles)
            set_shared_styles(r2_catalog, shared_styles)
        else:
            github_catalog["styles"] = shared_styles
            r2_catalog["styles"] = shared_styles

    write_catalog(args.catalog, github_catalog)
    write_catalog(args.r2_catalog_output, r2_catalog)
    if args.styles_only:
        print("Updated GitHub and R2 catalogs for shared styles.", flush=True)
    else:
        print(f"Updated GitHub and R2 catalogs for {len(updates)} region(s).", flush=True)
    print(f"R2 catalog contains {len(r2_catalog['regions'])} region(s) and "
          f"{len(r2_catalog['styles'])} style(s).", flush=True)


if __name__ == "__main__":
    main()

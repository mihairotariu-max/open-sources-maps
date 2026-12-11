#!/usr/bin/env python3
"""Keep only the newest timestamped R2 package folders for one region."""

from __future__ import annotations

import argparse
import json
import subprocess
from datetime import datetime


VERSION_FORMAT = "%d.%m.%Y-%H-%M"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--bucket", required=True)
    parser.add_argument("--region-id", required=True)
    parser.add_argument("--endpoint-url", required=True)
    parser.add_argument("--keep-versions", type=int, default=2)
    return parser.parse_args()


def run_aws(arguments: list[str]) -> dict:
    try:
        result = subprocess.run(arguments, check=True, capture_output=True, text=True)
    except subprocess.CalledProcessError as error:
        stderr = (error.stderr or "").strip()
        raise RuntimeError(f"AWS CLI failed while listing R2 versions: {stderr or error}") from error
    return json.loads(result.stdout)


def main() -> None:
    args = parse_args()
    if args.keep_versions < 1:
        raise ValueError("At least one R2 version must be retained.")
    region_prefix = f"releases/{args.region_id}/"
    response = run_aws([
        "aws", "s3api", "list-objects-v2",
        "--bucket", args.bucket,
        "--prefix", region_prefix,
        "--delimiter", "/",
        "--endpoint-url", args.endpoint_url,
        "--region", "auto",
        "--output", "json",
    ])
    versions = []
    for item in response.get("CommonPrefixes", []):
        prefix = str(item.get("Prefix") or "")
        suffix = prefix.removeprefix(region_prefix).strip("/")
        try:
            timestamp = datetime.strptime(suffix, VERSION_FORMAT)
        except ValueError as error:
            raise RuntimeError(f"Unexpected version folder under {region_prefix}: {prefix}") from error
        versions.append((timestamp, suffix, prefix))

    versions.sort(key=lambda version: version[0], reverse=True)
    retained = versions[:args.keep_versions]
    expired = versions[args.keep_versions:]
    print(f"R2 versions for {args.region_id}: found={len(versions)}, keeping={len(retained)}.", flush=True)
    for _, suffix, _ in retained:
        print(f"Keeping R2 version {args.region_id}/{suffix}.", flush=True)
    for _, suffix, prefix in expired:
        object_url = f"s3://{args.bucket}/{prefix}"
        print(f"Deleting expired R2 version {args.region_id}/{suffix}.", flush=True)
        subprocess.run([
            "aws", "s3", "rm", object_url,
            "--recursive",
            "--endpoint-url", args.endpoint_url,
            "--region", "auto",
            "--only-show-errors",
        ], check=True)
    print(f"R2 retention complete for {args.region_id}.", flush=True)


if __name__ == "__main__":
    main()

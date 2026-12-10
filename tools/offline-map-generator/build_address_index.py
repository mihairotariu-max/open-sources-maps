#!/usr/bin/env python3
"""Build the app's offline address-search SQLite database from an OSM PBF."""

from __future__ import annotations

import argparse
import os
import re
import sqlite3
import sys
from datetime import datetime
from pathlib import Path


SCRIPT_DIR = Path(__file__).resolve().parent
TOOLS_DIR = SCRIPT_DIR.parents[1]
DEFAULT_PBF_DIR = TOOLS_DIR / "put pbf files here"
OUTPUT_DIR = TOOLS_DIR / "output"

ADDRESS_KEYS = (
    "addr:housenumber",
    "addr:street",
    "addr:place",
    "addr:postcode",
    "addr:city",
    "addr:suburb",
    "addr:district",
    "addr:unit",
    "addr:full",
)
ADDRESS_PARTS = (
    "addr:housenumber",
    "addr:street",
    "addr:place",
    "addr:unit",
    "addr:floor",
    "addr:postcode",
    "addr:city",
    "addr:suburb",
    "addr:district",
    "addr:county",
    "addr:state",
    "addr:country",
)
PLACE_VALUES = {
    "city",
    "town",
    "village",
    "hamlet",
    "suburb",
    "neighbourhood",
    "quarter",
    "locality",
}
POI_KEYS = {
    "amenity",
    "shop",
    "tourism",
    "leisure",
    "office",
    "healthcare",
    "craft",
}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Create one address_search_offline-<region>.sqlite index per OpenStreetMap PBF extract."
    )
    parser.add_argument(
        "--input",
        type=Path,
        nargs="+",
        help=f"one or more OSM .pbf inputs (default: every .pbf in {DEFAULT_PBF_DIR})",
    )
    parser.add_argument(
        "--output",
        type=Path,
        help="SQLite output path (default: output/address_search_offline-<region>.sqlite)",
    )
    return parser.parse_args()


def find_inputs(explicit_paths: list[Path] | None) -> list[Path]:
    if explicit_paths is not None:
        sources = [path.expanduser().resolve() for path in explicit_paths]
        for source in sources:
            if not source.is_file() or source.suffix.lower() != ".pbf":
                raise ValueError(f"Input must be an existing .pbf file: {source}")
        return sources

    candidates = sorted(path.resolve() for path in DEFAULT_PBF_DIR.glob("*.pbf") if path.is_file())
    if not candidates:
        raise ValueError(f"No .pbf file found in {DEFAULT_PBF_DIR}")
    return candidates


def default_output_path(source: Path, version: str) -> Path:
    name = source.name
    if name.lower().endswith(".osm.pbf"):
        region = name[:-len(".osm.pbf")]
    else:
        region = source.stem
    region = re.sub(r"-(?:latest|\d{6}|\d{8})$", "", region, flags=re.IGNORECASE)
    safe_region = "".join(char if char.isalnum() or char in "._-" else "_" for char in region)
    return OUTPUT_DIR / version / f"address_search_offline-{safe_region}-{version}.sqlite"


def point_for_way(way: object) -> tuple[float, float] | None:
    """Return the mean of available vertex coordinates as a representative point."""
    longitude_sum = 0.0
    latitude_sum = 0.0
    count = 0
    for node in way.nodes:
        location = node.location
        if location.valid():
            longitude_sum += location.lon
            latitude_sum += location.lat
            count += 1
    if not count:
        return None
    return latitude_sum / count, longitude_sum / count


def address_text(tags: dict[str, str]) -> str:
    full_address = tags.get("addr:full", "").strip()
    if full_address:
        return full_address

    parts: list[str] = []
    for key in ADDRESS_PARTS:
        value = tags.get(key, "").strip()
        if value and value not in parts:
            parts.append(value)
    return ", ".join(parts)


def should_index(tags: dict[str, str]) -> bool:
    has_address = any(tags.get(key, "").strip() for key in ADDRESS_KEYS)
    has_place = tags.get("place", "") in PLACE_VALUES
    has_named_poi = bool(tags.get("name", "").strip()) and any(
        tags.get(key, "").strip() for key in POI_KEYS
    )
    return has_address or has_place or has_named_poi


class AddressHandler:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection
        self.insert = connection.cursor()
        self.rows_written = 0

    def add(self, tags: dict[str, str], latitude: float, longitude: float) -> None:
        address = address_text(tags)
        name = tags.get("name", "").strip()
        if not name:
            house_number = tags.get("addr:housenumber", "").strip()
            street = tags.get("addr:street", "").strip()
            place = tags.get("addr:place", "").strip()
            name = " ".join(part for part in (house_number, street or place) if part)
        if not name:
            name = tags.get("name:en", "").strip() or address or tags.get("place", "").strip()
        if not address:
            address = tags.get("place", "").replace("_", " ").strip()
        if not name and not address:
            return

        self.insert.execute(
            "INSERT INTO addresses(name, address, latitude, longitude) VALUES (?, ?, ?, ?)",
            (name, address, latitude, longitude),
        )
        self.rows_written += 1
        if self.rows_written % 5000 == 0:
            self.connection.commit()

    def node(self, node: object) -> None:
        if node.location.valid():
            tags = {tag.k: tag.v for tag in node.tags}
            if should_index(tags):
                self.add(tags, node.location.lat, node.location.lon)

    def way(self, way: object) -> None:
        tags = {tag.k: tag.v for tag in way.tags}
        if not should_index(tags):
            return
        point = point_for_way(way)
        if point is not None:
            latitude, longitude = point
            self.add(tags, latitude, longitude)


def build_database(source: Path, destination: Path) -> int:
    try:
        import osmium
    except ImportError as error:
        raise RuntimeError(
            "PyOsmium is not installed. From this folder, run:\n"
            "  py -3 -m pip install -r requirements.txt"
        ) from error

    destination = destination.expanduser().resolve()
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(destination.name + ".partial")
    if temporary.exists():
        temporary.unlink()

    try:
        connection = sqlite3.connect(temporary)
        try:
            connection.execute(
                "CREATE TABLE addresses ("
                "name TEXT, address TEXT, latitude REAL, longitude REAL)"
            )

            class PyOsmiumAddressHandler(osmium.SimpleHandler, AddressHandler):
                def __init__(self, database: sqlite3.Connection) -> None:
                    osmium.SimpleHandler.__init__(self)
                    AddressHandler.__init__(self, database)

                def node(self, node: object) -> None:
                    AddressHandler.node(self, node)

                def way(self, way: object) -> None:
                    AddressHandler.way(self, way)

            handler = PyOsmiumAddressHandler(connection)
            print(f"Reading: {source}")
            print("Extracting mapped addresses and named places/POIs...")
            handler.apply_file(os.fspath(source), locations=True)
            connection.commit()
            rows_written = handler.rows_written
            print("Building the full-text address index...")
            connection.execute(
                "CREATE VIRTUAL TABLE addresses_fts "
                "USING fts4(content='addresses', name, address)"
            )
            connection.execute("INSERT INTO addresses_fts(addresses_fts) VALUES('rebuild')")
            connection.execute("INSERT INTO addresses_fts(addresses_fts) VALUES('optimize')")
            connection.commit()
        finally:
            connection.close()

        temporary.replace(destination)
        return rows_written
    except Exception:
        if temporary.exists():
            temporary.unlink()
        raise


def main() -> int:
    args = parse_args()
    version = datetime.now().strftime("%d.%m.%Y-%H-%M")
    try:
        sources = find_inputs(args.input)
        if args.output is not None and len(sources) != 1:
            raise ValueError("--output can only be used when building an index from exactly one PBF.")

        destinations = [
            args.output.expanduser().resolve()
            if args.output is not None
            else default_output_path(source, version).resolve()
            for source in sources
        ]
        destination_keys = [os.path.normcase(os.fspath(path)) for path in destinations]
        if len(destination_keys) != len(set(destination_keys)):
            raise ValueError("Multiple inputs would write to the same output path; use unique PBF filenames.")
    except Exception as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1

    failed_count = 0
    for index, (source, destination) in enumerate(zip(sources, destinations), start=1):
        print(f"\n[{index}/{len(sources)}] Building index for {source.name}")
        try:
            rows_written = build_database(source, destination)
        except Exception as error:
            print(f"ERROR building {source.name}: {error}", file=sys.stderr)
            failed_count += 1
            continue

        print(f"Created: {destination}")
        print(f"Indexed features: {rows_written:,}")

    if failed_count:
        print(f"\nFinished with {failed_count} failed index build(s) out of {len(sources)}.", file=sys.stderr)
        return 1

    print(f"\nFinished: {len(sources)} address index(es) created.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

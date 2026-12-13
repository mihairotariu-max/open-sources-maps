#!/usr/bin/env python3
"""Download and bundle one configured offline map style and its glyphs."""

from __future__ import annotations

import argparse
import gzip
import json
import shutil
import tempfile
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path


def download(url: str, destination: Path) -> None:
    request = urllib.request.Request(url, headers={"User-Agent": "Postie-Offline-Map-Builder"})
    with urllib.request.urlopen(request, timeout=60) as response, destination.open("wb") as output:
        shutil.copyfileobj(response, output, length=1024 * 1024)


def read_varint(data: bytes, offset: int) -> tuple[int, int]:
    value = 0
    shift = 0
    while offset < len(data):
        byte = data[offset]
        offset += 1
        value |= (byte & 0x7f) << shift
        if byte < 0x80:
            return value, offset
        shift += 7
        if shift >= 70:
            break
    raise ValueError("Invalid varint in glyph PBF.")


def protobuf_fields(data: bytes):
    offset = 0
    while offset < len(data):
        key, offset = read_varint(data, offset)
        field_number, wire_type = key >> 3, key & 7
        if field_number == 0:
            raise ValueError("Invalid field number in glyph PBF.")
        if wire_type == 0:
            value, offset = read_varint(data, offset)
        elif wire_type == 1:
            end = offset + 8
            if end > len(data):
                raise ValueError("Truncated fixed64 field in glyph PBF.")
            value, offset = data[offset:end], end
        elif wire_type == 2:
            length, offset = read_varint(data, offset)
            end = offset + length
            if end > len(data):
                raise ValueError("Truncated length-delimited field in glyph PBF.")
            value, offset = data[offset:end], end
        elif wire_type == 5:
            end = offset + 4
            if end > len(data):
                raise ValueError("Truncated fixed32 field in glyph PBF.")
            value, offset = data[offset:end], end
        else:
            raise ValueError(f"Unsupported wire type {wire_type} in glyph PBF.")
        yield field_number, wire_type, value


def encode_varint(value: int) -> bytes:
    encoded = bytearray()
    while value > 0x7f:
        encoded.append((value & 0x7f) | 0x80)
        value >>= 7
    encoded.append(value)
    return bytes(encoded)


def encode_bytes_field(field_number: int, value: bytes) -> bytes:
    return (encode_varint((field_number << 3) | 2)
            + encode_varint(len(value)) + value)


def read_glyph_stack(path: Path) -> tuple[str, str, dict[int, bytes], bool]:
    payload = path.read_bytes()
    compressed = payload.startswith(b"\x1f\x8b")
    if compressed:
        payload = gzip.decompress(payload)
    stacks = [value for field, wire, value in protobuf_fields(payload)
              if field == 1 and wire == 2]
    if not stacks:
        raise ValueError(f"Glyph PBF has no font stack: {path}")
    name = ""
    glyph_range = path.stem
    glyphs: dict[int, bytes] = {}
    for stack in stacks:
        for field, wire, value in protobuf_fields(stack):
            if field == 1 and wire == 2:
                name = value.decode("utf-8")
            elif field == 2 and wire == 2:
                glyph_range = value.decode("utf-8")
            elif field == 3 and wire == 2:
                glyph_id = next((field_value for field_number, field_wire, field_value
                                 in protobuf_fields(value)
                                 if field_number == 1 and field_wire == 0), None)
                if glyph_id is not None:
                    glyphs.setdefault(glyph_id, value)
    return name, glyph_range, glyphs, compressed


def composite_font_stack(fonts_root: Path, stack_names: list[str]) -> Path:
    composite_name = ",".join(stack_names)
    source_directories = [fonts_root / name for name in stack_names]
    range_names = sorted({glyph.name for directory in source_directories
                          if directory.is_dir() for glyph in directory.glob("*.pbf")})
    destination = fonts_root / composite_name
    for range_name in range_names:
        merged_glyphs: dict[int, bytes] = {}
        glyph_range = Path(range_name).stem
        compressed = False
        for directory in source_directories:
            source = directory / range_name
            if not source.is_file():
                continue
            _, glyph_range, glyphs, source_compressed = read_glyph_stack(source)
            compressed = compressed or source_compressed
            for glyph_id, glyph in glyphs.items():
                merged_glyphs.setdefault(glyph_id, glyph)
        if not merged_glyphs:
            continue
        stack_payload = (encode_bytes_field(1, composite_name.encode("utf-8"))
                         + encode_bytes_field(2, glyph_range.encode("utf-8")))
        for glyph_id in sorted(merged_glyphs):
            stack_payload += encode_bytes_field(3, merged_glyphs[glyph_id])
        output = encode_bytes_field(1, stack_payload)
        if compressed:
            output = gzip.compress(output, mtime=0)
        destination.mkdir(parents=True, exist_ok=True)
        (destination / range_name).write_bytes(output)
    return destination


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--style-id", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()

    config = json.loads(args.config.read_text(encoding="utf-8"))
    if config.get("schemaVersion") != 1 or not isinstance(config.get("styles"), list):
        raise ValueError("The offline map style configuration has an unsupported format.")
    style_config = next((item for item in config["styles"]
                         if item.get("id") == args.style_id), None)
    if style_config is None:
        raise ValueError(f"Style {args.style_id} is not present in the configuration.")
    style_source = style_config.get("styleSource") or {}
    fonts_source = style_config.get("fontsSource") or {}
    style_repository = str(style_source.get("repository") or "").strip()
    style_branch = str(style_source.get("branch") or "").strip()
    style_file = str(style_source.get("styleFile") or "style-local.json").strip()
    fonts_repository = str(fonts_source.get("repository") or "").strip()
    fonts_branch = str(fonts_source.get("branch") or "").strip()
    if not all((style_repository, style_branch, style_file, fonts_repository, fonts_branch)):
        raise ValueError(f"Style {args.style_id} must define style and font GitHub sources.")
    style_url = (f"https://github.com/{style_repository}/archive/refs/heads/"
                 f"{urllib.parse.quote(style_branch, safe='/')}.zip")
    fonts_url = (f"https://github.com/{fonts_repository}/archive/refs/heads/"
                 f"{urllib.parse.quote(fonts_branch, safe='/')}.zip")
    required_stacks = [str(stack) for stack in fonts_source.get("requiredStacks", [])]

    args.output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="postie-offline-style-") as temporary:
        root = Path(temporary)
        style_archive = root / "style.zip"
        fonts_archive = root / "fonts.zip"
        style_extract = root / "style"
        fonts_extract = root / "fonts"
        bundle = root / "bundle"
        bundle.mkdir()
        download(style_url, style_archive)
        download(fonts_url, fonts_archive)
        with zipfile.ZipFile(style_archive) as archive:
            archive.extractall(style_extract)
        with zipfile.ZipFile(fonts_archive) as archive:
            archive.extractall(fonts_extract)

        style_directories = list(style_extract.iterdir())
        font_directories = list(fonts_extract.iterdir())
        if not style_directories or not font_directories:
            raise RuntimeError("The style or font archive did not contain its expected folder.")
        style_source_dir = style_directories[0]
        font_source_dir = font_directories[0]
        source_style = style_source_dir / style_file
        if not source_style.is_file():
            raise RuntimeError(f"The configured style archive did not contain {style_file}.")

        style = json.loads(source_style.read_text(encoding="utf-8"))
        style["sprite"] = "sprite"
        style["glyphs"] = "fonts/{fontstack}/{range}.pbf"
        (bundle / "style.json").write_text(
            json.dumps(style, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        for sprite in style_source_dir.glob("sprite*"):
            if sprite.is_file():
                shutil.copy2(sprite, bundle / sprite.name)

        fonts_root = bundle / "fonts"
        directory_prefix = str(fonts_source.get("directoryPrefixToStrip") or "Klokantech ")
        font_stack_directories = {glyph.parent for glyph in fonts_extract.rglob("*.pbf")}
        for font_stack in sorted(font_stack_directories):
            font_stack_name = (font_stack.name[len(directory_prefix):].lstrip()
                               if directory_prefix and font_stack.name.startswith(directory_prefix)
                               else font_stack.name)
            destination = fonts_root / font_stack_name
            destination.mkdir(parents=True, exist_ok=True)
            for glyph in font_stack.glob("*.pbf"):
                shutil.copy2(glyph, destination / glyph.name)

        # OpenMapTiles does not always publish the italic Noto stack. Preserve the
        # previous bundle behavior by using regular glyphs for that stack when needed.
        regular = fonts_root / "Noto Sans Regular"
        italic = fonts_root / "Noto Sans Italic"
        if not (italic / "0-255.pbf").is_file() and (regular / "0-255.pbf").is_file():
            italic.mkdir(parents=True, exist_ok=True)
            for glyph in regular.glob("*.pbf"):
                destination = italic / glyph.name
                if not destination.exists():
                    shutil.copy2(glyph, destination)

        for fallback in fonts_source.get("fallbacks", []):
            source_stack = str(fallback.get("source") or "")
            target_stack = str(fallback.get("target") or "")
            source_directory = fonts_root / source_stack
            target_directory = fonts_root / target_stack
            if source_directory.is_dir() and target_stack:
                target_directory.mkdir(parents=True, exist_ok=True)
                for glyph in source_directory.glob("*.pbf"):
                    destination = target_directory / glyph.name
                    if not destination.exists():
                        shutil.copy2(glyph, destination)

        composite_stacks = set()
        for layer in style.get("layers", []):
            layout = layer.get("layout") or {}
            font_stack = layout.get("text-font")
            if isinstance(font_stack, list):
                names = [str(name) for name in font_stack if str(name)]
                if len(names) > 1:
                    composite_stacks.add(tuple(names))
        for stack_names in sorted(composite_stacks):
            composite_font_stack(fonts_root, list(stack_names))

        missing = [stack for stack in required_stacks
                   if not (fonts_root / stack / "0-255.pbf").is_file()]
        if missing:
            raise RuntimeError("Required 0-255 glyph files are missing: " + ", ".join(missing))
        missing_composites = [",".join(stack) for stack in composite_stacks
                              if not (fonts_root / ",".join(stack) / "0-255.pbf").is_file()]
        if missing_composites:
            raise RuntimeError("Required composite 0-255 glyph files are missing: "
                               + ", ".join(missing_composites))

        with zipfile.ZipFile(args.output, "w", compression=zipfile.ZIP_DEFLATED,
                             compresslevel=6) as archive:
            for path in sorted(bundle.rglob("*")):
                if not path.is_file():
                    continue
                entry = zipfile.ZipInfo(path.relative_to(bundle).as_posix(),
                                        date_time=(1980, 1, 1, 0, 0, 0))
                entry.compress_type = zipfile.ZIP_DEFLATED
                entry.create_system = 3
                entry.external_attr = 0o100644 << 16
                archive.writestr(entry, path.read_bytes(), compress_type=zipfile.ZIP_DEFLATED,
                                 compresslevel=6)
    if not args.output.is_file() or args.output.stat().st_size == 0:
        raise RuntimeError("The style ZIP was not created.")


if __name__ == "__main__":
    main()

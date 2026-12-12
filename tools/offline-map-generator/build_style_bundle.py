#!/usr/bin/env python3
"""Download and bundle one configured offline map style and its glyphs."""

from __future__ import annotations

import argparse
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
        missing = [stack for stack in required_stacks
                   if not (fonts_root / stack / "0-255.pbf").is_file()]
        if missing:
            raise RuntimeError("Required 0-255 glyph files are missing: " + ", ".join(missing))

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

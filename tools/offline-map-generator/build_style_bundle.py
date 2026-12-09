#!/usr/bin/env python3
"""Download and bundle the app's offline OSM Bright style and glyphs."""

from __future__ import annotations

import argparse
import json
import shutil
import tempfile
import urllib.request
import zipfile
from pathlib import Path


STYLE_URL = "https://github.com/openmaptiles/osm-bright-gl-style/archive/refs/heads/gh-pages.zip"
FONTS_URL = "https://github.com/openmaptiles/fonts/archive/refs/heads/gh-pages.zip"
REQUIRED_STACKS = ("Noto Sans Bold", "Noto Sans Italic", "Noto Sans Regular")


def download(url: str, destination: Path) -> None:
    request = urllib.request.Request(url, headers={"User-Agent": "Postie-Offline-Map-Builder"})
    with urllib.request.urlopen(request, timeout=60) as response, destination.open("wb") as output:
        shutil.copyfileobj(response, output, length=1024 * 1024)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()

    args.output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="postie-offline-style-") as temporary:
        root = Path(temporary)
        style_archive = root / "style.zip"
        fonts_archive = root / "fonts.zip"
        style_extract = root / "style"
        fonts_extract = root / "fonts"
        bundle = root / "bundle"
        bundle.mkdir()
        download(STYLE_URL, style_archive)
        download(FONTS_URL, fonts_archive)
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
        source_style = style_source_dir / "style-local.json"
        if not source_style.is_file():
            raise RuntimeError("The OSM Bright archive did not contain style-local.json.")

        style = json.loads(source_style.read_text(encoding="utf-8"))
        style["sprite"] = "sprite"
        style["glyphs"] = "fonts/{fontstack}/{range}.pbf"
        (bundle / "style.json").write_text(
            json.dumps(style, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        for sprite in style_source_dir.glob("sprite*"):
            if sprite.is_file():
                shutil.copy2(sprite, bundle / sprite.name)

        fonts_root = bundle / "fonts"
        for font_stack in font_source_dir.iterdir():
            if not font_stack.is_dir():
                continue
            font_stack_name = font_stack.name.removeprefix("Klokantech ")
            glyphs = list(font_stack.glob("*.pbf"))
            if glyphs:
                destination = fonts_root / font_stack_name
                destination.mkdir(parents=True, exist_ok=True)
                for glyph in glyphs:
                    shutil.copy2(glyph, destination / glyph.name)

        regular = fonts_root / "Noto Sans Regular"
        italic = fonts_root / "Noto Sans Italic"
        if not (italic / "0-255.pbf").is_file() and (regular / "0-255.pbf").is_file():
            italic.mkdir(parents=True, exist_ok=True)
            for glyph in regular.glob("*.pbf"):
                destination = italic / glyph.name
                if not destination.exists():
                    shutil.copy2(glyph, destination)
        missing = [stack for stack in REQUIRED_STACKS
                   if not (fonts_root / stack / "0-255.pbf").is_file()]
        if missing:
            raise RuntimeError("Required 0-255 glyph files are missing: " + ", ".join(missing))

        with zipfile.ZipFile(args.output, "w", compression=zipfile.ZIP_DEFLATED,
                             compresslevel=6) as archive:
            for path in bundle.rglob("*"):
                if path.is_file():
                    archive.write(path, path.relative_to(bundle).as_posix())
    if not args.output.is_file() or args.output.stat().st_size == 0:
        raise RuntimeError("The style ZIP was not created.")


if __name__ == "__main__":
    main()

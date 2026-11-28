"""Build the player download from an explicit list of runtime files."""

import argparse
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile


RELEASE = Path(__file__).resolve().parents[1]
PLAYER_FILES = (
    "README.md",
    "Installa.ps1",
    "Ripristina.ps1",
    "app/ffxiv_engine.py",
    "app/bundle_io.py",
    "app/ui_texture_lang_redirect.py",
    "tools/install_verified_candidate.py",
    "tools/restore_release.py",
)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("exd", type=Path, help="Verified translation archive")
    parser.add_argument("glyphs", type=Path, help="Verified level glyph archive")
    parser.add_argument("output", type=Path, help="Path to the new player ZIP")
    args = parser.parse_args()
    files = {name: RELEASE / name for name in PLAYER_FILES}
    files.update({
        "LICENSE": RELEASE.parents[1] / "LICENSE",
        "Interpresona-R1111-2026.11.03-exd-release.zip": args.exd,
        "ffxiv-r1111-glifo-livello-axis-20261128.zip": args.glyphs,
    })
    for source in files.values():
        if not source.is_file():
            parser.error(f"Missing package input: {source}")

    with ZipFile(args.output, "x", ZIP_DEFLATED) as archive:
        for name, source in files.items():
            archive.write(source, name)


if __name__ == "__main__":
    main()

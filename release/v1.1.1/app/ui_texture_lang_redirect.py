"""Point the French localized UI icon textures at their English data.

Localized icons live in ``ui/icon/<group>/<lang>/<id>[_hr1].tex`` inside the
UI category (``060000.win32.index``/``index2``). The French client reads the
``fr`` paths; this tool rewrites only those index entries so that they point at
the data block of the matching ``en`` path. No DAT byte is written or copied.

Usage::

    ui_texture_lang_redirect.py                 # dry run (plan only)
    ui_texture_lang_redirect.py --apply         # backup indexes, redirect, verify
    ui_texture_lang_redirect.py --restore DIR   # put the backed-up indexes back

The two index files are backed up (with SHA-256) under
``backups/ui-tex-redirect-<UTC>/`` before writing; a report goes to
``history/ui-tex-redirect-<UTC>/report.json``. A game update replaces the
indexes, so the redirect has to be applied again after every patch.
"""
from __future__ import annotations

import argparse
import binascii
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import struct
import sys

_APP_DIR = Path(__file__).resolve().parent
if str(_APP_DIR) not in sys.path:
    sys.path.insert(0, str(_APP_DIR))

INDEX_NAME = "060000.win32.index"
INDEX2_NAME = "060000.win32.index2"
SOURCE_LANG = "en"
TARGET_LANG = "fr"
GROUPS = range(0, 1_000_000, 1000)
VARIANTS = ("", "_hr1")


def crc32_lower(value: str) -> int:
    return binascii.crc32(value.lower().encode("utf-8")) ^ 0xFFFFFFFF


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _table(raw: bytes) -> tuple[int, int]:
    return struct.unpack_from("<II", raw, 1032)


def _index1(raw: bytes) -> dict:
    """(folder_hash, name_hash) -> (byte position of the offset word, raw offset)."""
    offset, size = _table(raw)
    entries = {}
    for pos in range(offset, offset + size, 16):
        name_hash, folder_hash, raw_offset = struct.unpack_from("<III", raw, pos)
        entries[(folder_hash, name_hash)] = (pos + 8, raw_offset)
    return entries


def _index2(raw: bytes) -> dict:
    """full_path_hash -> (byte position of the offset word, raw offset)."""
    offset, size = _table(raw)
    entries = {}
    for pos in range(offset, offset + size, 8):
        path_hash, raw_offset = struct.unpack_from("<II", raw, pos)
        entries[path_hash] = (pos + 4, raw_offset)
    return entries


def plan(sqpack: Path) -> dict:
    """Read-only list of fr icon paths with an en twin, from both indexes."""
    raw1 = (sqpack / INDEX_NAME).read_bytes()
    raw2 = (sqpack / INDEX2_NAME).read_bytes()
    e1, e2 = _index1(raw1), _index2(raw2)
    folders = {folder for folder, _ in e1}
    moves, missing_index2 = [], []
    for group in GROUPS:
        target_folder = f"ui/icon/{group:06d}/{TARGET_LANG}"
        source_folder = f"ui/icon/{group:06d}/{SOURCE_LANG}"
        hf, hs = crc32_lower(target_folder), crc32_lower(source_folder)
        if hf not in folders or hs not in folders:
            continue
        for icon in range(group, group + 1000):
            for variant in VARIANTS:
                name = f"{icon:06d}{variant}.tex"
                hn = crc32_lower(name)
                target, source = e1.get((hf, hn)), e1.get((hs, hn))
                if target is None or source is None:
                    continue
                target_path, source_path = f"{target_folder}/{name}", f"{source_folder}/{name}"
                t2, s2 = e2.get(crc32_lower(target_path)), e2.get(crc32_lower(source_path))
                if t2 is None or s2 is None or t2[1] != target[1] or s2[1] != source[1]:
                    missing_index2.append(target_path)
                    continue
                moves.append({"path": target_path, "index_pos": target[0], "index2_pos": t2[0],
                              "old": target[1], "new": source[1]})
    return {"moves": moves, "missing_index2": missing_index2,
            "already_redirected": sum(1 for m in moves if m["old"] == m["new"])}


def _game_running_error() -> str:
    try:
        import ffxiv_engine
        return ffxiv_engine._inject_process_error() or ""
    except Exception as exc:  # the engine import needs the Studio settings
        return f"controllo processi non disponibile: {exc}"


def apply(sqpack: Path, project: Path) -> dict:
    error = _game_running_error()
    if error:
        raise RuntimeError(error)
    result = plan(sqpack)
    if result["missing_index2"]:
        raise RuntimeError(f"index e index2 non coincidono per {len(result['missing_index2'])} percorsi")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup = project / "backups" / f"ui-tex-redirect-{stamp}"
    backup.mkdir(parents=True)
    hashes = {}
    for name in (INDEX_NAME, INDEX2_NAME):
        shutil.copy2(sqpack / name, backup / name)
        hashes[name] = _sha(sqpack / name)
        if _sha(backup / name) != hashes[name]:
            raise RuntimeError(f"backup non verificato: {name}")
    (backup / "sha256.json").write_text(json.dumps(hashes, indent=1), encoding="utf-8")
    raw1 = bytearray((sqpack / INDEX_NAME).read_bytes())
    raw2 = bytearray((sqpack / INDEX2_NAME).read_bytes())
    for move in result["moves"]:
        struct.pack_into("<I", raw1, move["index_pos"], move["new"])
        struct.pack_into("<I", raw2, move["index2_pos"], move["new"])
    for name, raw in ((INDEX_NAME, raw1), (INDEX2_NAME, raw2)):
        temp = sqpack / (name + ".tmp")
        temp.write_bytes(bytes(raw))
        os.replace(temp, sqpack / name)
    check = plan(sqpack)
    redirected = sum(1 for m in check["moves"] if m["old"] == m["new"])
    report = {"kind": "ui-tex-redirect", "created_at": stamp, "sqpack": str(sqpack),
              "source_lang": SOURCE_LANG, "target_lang": TARGET_LANG,
              "moves": len(result["moves"]), "verified_redirected": redirected,
              "backup": str(backup), "backup_sha256": hashes,
              "after_sha256": {n: _sha(sqpack / n) for n in (INDEX_NAME, INDEX2_NAME)},
              "restore": f"ui_texture_lang_redirect.py --restore {backup}"}
    history = project / "history" / f"ui-tex-redirect-{stamp}"
    history.mkdir(parents=True)
    (history / "report.json").write_text(json.dumps(report, indent=1), encoding="utf-8")
    if redirected != len(result["moves"]):
        raise RuntimeError(f"verifica fallita: {redirected}/{len(result['moves'])}")
    return report


def restore(sqpack: Path, backup: Path) -> dict:
    error = _game_running_error()
    if error:
        raise RuntimeError(error)
    hashes = json.loads((backup / "sha256.json").read_text(encoding="utf-8"))
    for name, digest in hashes.items():
        if _sha(backup / name) != digest:
            raise RuntimeError(f"backup alterato: {name}")
    for name in hashes:
        temp = sqpack / (name + ".tmp")
        shutil.copy2(backup / name, temp)
        os.replace(temp, sqpack / name)
    return {"restored": {n: _sha(sqpack / n) == d for n, d in hashes.items()}}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--restore", type=Path, default=None, metavar="BACKUP_DIR")
    parser.add_argument("--sqpack", type=Path, default=None)
    args = parser.parse_args()
    project = _APP_DIR.parent
    sqpack = args.sqpack
    if sqpack is None:
        import ffxiv_engine
        sqpack = Path(ffxiv_engine.settings_snapshot()["sqpack_dir"])
    if args.restore:
        result = restore(sqpack, args.restore)
    elif args.apply:
        result = apply(sqpack, project)
    else:
        found = plan(sqpack)
        result = {"mode": "dry_run", "moves": len(found["moves"]),
                  "already_redirected": found["already_redirected"],
                  "missing_index2": len(found["missing_index2"]),
                  "examples": [m["path"] for m in found["moves"][:5]]}
    print(json.dumps(result, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Install an EXD candidate and English UI textures with a verified backup."""
import argparse
import errno
import hashlib
import json
import os
import re
import shutil
import struct
import sys
from tempfile import NamedTemporaryFile, TemporaryDirectory
from datetime import datetime
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT / "app"))

import ffxiv_engine as engine
import ui_texture_lang_redirect as textures

CASTBAR_PATH = "ui/uld/castbar.uld"
CASTBAR_ORIGINAL_SHA256 = "ca8ddaf29e2276f7476abb0bbc7d3530d5ff075f58c2483c68b53a31f0353caf"
CASTBAR_AXIS_SHA256 = "a344595186725d05745ba511371e2bdd5d7affb7288fb8c06a6e0253911c1216"
CASTBAR_TIMER_FONT_OFFSET = 5346

def digest(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()

def check_closed():
    if error := engine._inject_process_error():
        raise RuntimeError(error)


def replace_archive(source, destination):
    try:
        os.replace(source, destination)
    except OSError as error:
        if error.errno != errno.EXDEV and getattr(error, "winerror", None) != 17:
            raise
        with TemporaryDirectory(prefix=".interpresona-", dir=destination.parent) as temporary:
            staged = Path(temporary) / destination.name
            shutil.copy2(source, staged)
            if digest(staged) != digest(source):
                raise RuntimeError(f"Unverified SQPACK copy: {destination.name}")
            check_closed()
            os.replace(staged, destination)


def enable_guide_at_login(profile_root, backup):
    """Update the existing per-character setting without rewriting other preferences."""
    setting = re.compile(rb"(?m)^(PlayGuideLoginDisp[ \t]+)0([ \t]*\r?)$")
    updated = []
    errors = []
    for config in sorted(profile_root.glob("FFXIV_CHR*/COMMON.DAT")):
        temporary = None
        try:
            check_closed()
            old = config.read_bytes()
            new, count = setting.subn(rb"\g<1>1\g<2>", old)
            if count == 0:
                continue
            if count != 1:
                raise RuntimeError("Duplicate login guide setting")
            saved = backup / "character-config" / config.parent.name / config.name
            saved.parent.mkdir(parents=True, exist_ok=True)
            with saved.open("xb") as original:
                original.write(old)
            with NamedTemporaryFile(dir=config.parent, delete=False) as output:
                temporary = Path(output.name)
                output.write(new)
            check_closed()
            if config.read_bytes() != old:
                raise RuntimeError("Character settings changed during installation")
            os.replace(temporary, config)
            updated.append(config.parent.name)
        except (OSError, RuntimeError) as error:
            errors.append(str(error))
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
    return {"profiles_updated": len(updated), "errors": errors}

def select_sqpack(path):
    engine.SQPACK_DIR = str(path)
    engine.INDEX_PATH = str(path / "0a0000.win32.index")
    engine._invalidate_index_caches()

def verify_pages(expected):
    for name, sha in expected.items():
        pos = engine._index_entry(name)
        secondary = engine._index2_entry(name, pos[0]) if pos else None
        if not secondary or secondary[1:] != pos[2:]:
            raise RuntimeError(f"Index mismatch: {name}")
        if hashlib.sha256(engine.read_file(name) or b"").hexdigest() != sha:
            raise RuntimeError(f"EXD mismatch: {name}")


def asset_location(root, archive, path):
    index = str(root / archive)
    folder, _, filename = path.rpartition("/")
    primary = engine._index_entries(index).get(
        (engine.crc32_lower(folder), engine.crc32_lower(filename)))
    secondary = engine._index2_entries(index + "2").get(engine.crc32_lower(path))
    if not primary or not secondary or primary[1:] != secondary[1:] or primary[1] != 0:
        raise RuntimeError(f"Unexpected SQPACK location: {path}")
    return index, primary, secondary


def append_asset(location, modified):
    index, (position, dat_id, _), (position2, _, _) = location
    entry = engine._make_dat_entry(modified)
    valid, detail = engine._validate_dat_entry(entry, modified)
    if not valid:
        raise RuntimeError(detail)
    with open(engine._dat_path(index, dat_id), "ab") as dat:
        size = dat.tell()
        offset = (size + 127) & ~127
        encoded = struct.pack("<I", (offset // 8) | (dat_id << 1))
        dat.write(bytes(offset - size))
        dat.write(entry)
    for path, location in ((index, position + 8), (index + "2", position2 + 4)):
        with open(path, "r+b") as handle:
            handle.seek(location)
            handle.write(encoded)
    engine._invalidate_index_caches(index)


def patch_castbar_font(stage):
    location = asset_location(stage, textures.INDEX_NAME, CASTBAR_PATH)
    index, (_, dat_id, old_offset), _ = location
    original = engine.extract_file(dat_id, old_offset, index)
    if not original or hashlib.sha256(original).hexdigest() != CASTBAR_ORIGINAL_SHA256:
        raise RuntimeError("Unexpected cast bar ULD")
    field = CASTBAR_TIMER_FONT_OFFSET
    if original[field] != 2:
        raise RuntimeError("Unexpected cast bar timer font")
    modified = original[:field] + b"\x00" + original[field + 1:]
    if hashlib.sha256(modified).hexdigest() != CASTBAR_AXIS_SHA256:
        raise RuntimeError("Unexpected cast bar ULD after font replacement")
    append_asset(location, modified)
    verify_castbar_font(stage, CASTBAR_AXIS_SHA256)


def verify_castbar_font(root, expected):
    select_sqpack(root)
    index, (_, dat_id, offset), _ = asset_location(root, textures.INDEX_NAME, CASTBAR_PATH)
    data = engine.extract_file(dat_id, offset, index)
    if not data or hashlib.sha256(data).hexdigest() != expected:
        raise RuntimeError("Cast bar ULD verification failed")


COMMON_INDEX = "000000.win32.index"
LEVEL_FONTS = {f"common/font/axis_{size}.fdt" for size in (12, 14, 18, 36, 96)}
LEVEL_EN = int.from_bytes(chr(0xE06A).encode("utf-8"), "big")
LEVEL_FR = int.from_bytes(chr(0xE06C).encode("utf-8"), "big")


def level_glyph_record(font, character):
    if font[:8] != b"fcsv0100":
        raise RuntimeError("Unexpected Axis font header")
    header, kerning = struct.unpack_from("<II", font, 8)
    if font[header:header + 4] != b"fthd":
        raise RuntimeError("Unexpected Axis glyph table")
    count = struct.unpack_from("<I", font, header + 4)[0]
    start = header + 32
    if start + 16 * count != kerning or kerning > len(font):
        raise RuntimeError("Unexpected Axis glyph count")
    matches = [position + 6 for position in range(start, kerning, 16)
               if struct.unpack_from("<I", font, position)[0] == character]
    if len(matches) != 1:
        raise RuntimeError("Expected a unique Axis level glyph")
    return matches[0]


def verify_level_fonts(root, expected):
    select_sqpack(root)
    for name, sha in expected.items():
        index, (_, dat_id, offset), _ = asset_location(root, COMMON_INDEX, name)
        raw = engine.extract_file(dat_id, offset, index)
        if hashlib.sha256(raw or b"").hexdigest() != sha:
            raise RuntimeError(f"Level glyph verification failed: {name}")


def patch_level_fonts(stage, package, build):
    select_sqpack(stage)
    expected = {}
    with ZipFile(package) as archive:
        spec = json.loads(archive.read("manifest.json"))
        if spec["build"] != build or spec["targets"].keys() != LEVEL_FONTS:
            raise RuntimeError("Unexpected level glyph manifest")
        for name, record in spec["targets"].items():
            location = asset_location(stage, COMMON_INDEX, name)
            index, (_, dat_id, offset), _ = location
            original = engine.extract_file(dat_id, offset, index)
            modified = archive.read(name)
            sha = hashlib.sha256(modified).hexdigest()
            if sha != record["after_sha256"]:
                raise RuntimeError(f"Incorrect level glyph patch: {name}")
            original_sha = hashlib.sha256(original or b"").hexdigest()
            expected[name] = sha
            if original_sha == sha:
                continue
            position = record["offset"]
            source, target = bytes.fromhex(record["before_hex"]), bytes.fromhex(record["after_hex"])
            if (original_sha != record["before_sha256"] or len(source) != 10 or len(target) != 10
                    or original[position:position + 10] != source
                    or modified != original[:position] + target + original[position + 10:]):
                raise RuntimeError(f"Unexpected original level glyph: {name}")
            english = level_glyph_record(original, LEVEL_EN)
            if position != level_glyph_record(original, LEVEL_FR) or target != original[english:english + 10]:
                raise RuntimeError(f"Unexpected level glyph replacement: {name}")
            append_asset(location, modified)
    verify_level_fonts(stage, expected)
    return expected

def candidate_changes(base, candidate):
    old = json.loads(base.read("offline-verification.json"))["page_sha256"]
    target = json.loads(candidate.read("offline-verification.json"))["page_sha256"]
    if old.keys() != target.keys():
        raise RuntimeError("Candidate inventory differs from baseline")
    changes = [name for name, sha in target.items() if old[name] != sha]
    return old, target, changes


def write_delta(base_path, candidate_path, output):
    with ZipFile(base_path) as base, ZipFile(candidate_path) as candidate:
        _, target, changes = candidate_changes(base, candidate)
        with TemporaryDirectory(prefix=".ffxiv-delta-", dir=output.parent) as temporary:
            stage = Path(temporary) / output.name
            with ZipFile(stage, "w", ZIP_DEFLATED) as delta:
                delta.writestr("offline-verification.json",
                               candidate.read("offline-verification.json"))
                for name in sorted(changes):
                    raw = candidate.read(name)
                    if hashlib.sha256(raw).hexdigest() != target[name]:
                        raise RuntimeError(f"Candidate checksum mismatch: {name}")
                    delta.writestr(name, raw)
            with ZipFile(stage) as delta:
                if error := delta.testzip():
                    raise RuntimeError(f"Damaged delta entry: {error}")
            os.link(stage, output)
    return len(changes)


def prepare_stage(stage, base_path, candidate_path):
    select_sqpack(stage)
    with ZipFile(candidate_path) as candidate:
        if base_path is None:
            target = release_inventory(candidate)
            old = {name: hashlib.sha256(engine.read_file(name) or b"").hexdigest()
                   for name in target}
            changes = [name for name, sha in target.items() if old[name] != sha]
            prefix = "exd/"
        else:
            with ZipFile(base_path) as base:
                old, target, changes = candidate_changes(base, candidate)
            prefix = ""
        verify_pages(old)
        print(f"{len(changes)} EXD pages to apply", flush=True)
        locations = {}
        for name in changes:
            location = engine._index_entry(name)
            if not location or location[0] != engine.INDEX_PATH:
                raise RuntimeError(f"Unexpected index location: {name}")
            secondary = engine._index2_entry(name, location[0])
            if not secondary or secondary[1:] != location[2:]:
                raise RuntimeError(f"Index mismatch: {name}")
            locations[name] = location, secondary[0]
        index_path = stage / "0a0000.win32.index"
        index2_path = stage / "0a0000.win32.index2"
        with index_path.open("r+b") as index, index2_path.open("r+b") as index2:
            for i, name in enumerate(changes, 1):
                raw = candidate.read(prefix + name)
                if hashlib.sha256(raw).hexdigest() != target[name]:
                    raise RuntimeError(f"Candidate checksum mismatch: {name}")
                (_, position, dat_id, _), position2 = locations[name]
                entry = engine._make_dat_entry(raw)
                valid, detail = engine._validate_dat_entry(entry, raw)
                if not valid:
                    raise RuntimeError(f"{name}: {detail}")
                dat_path = Path(engine._dat_path(str(index_path), dat_id))
                with dat_path.open("ab") as dat:
                    size = dat.tell()
                    offset = (size + 127) & ~127
                    encoded = struct.pack("<I", (offset // 8) | (dat_id << 1))
                    dat.write(bytes(offset - size))
                    dat.write(entry)
                index.seek(position + 8)
                index.write(encoded)
                index2.seek(position2 + 4)
                index2.write(encoded)
                if i % 500 == 0:
                    print(f"{i}/{len(changes)} EXD pages prepared", flush=True)
    engine._invalidate_index_caches()
    verify_pages(target)
    ui = textures.apply(stage, stage)
    print(f"{ui['verified_redirected']} English UI paths verified in staging", flush=True)
    return target, len(changes), ui["verified_redirected"]


def release_inventory(candidate):
    release = json.loads(candidate.read("exd-manifest.json"))
    if release["version"] not in ("R1111", "v1.0") or release["game_version"] != "2026.11.03.0000.0000":
        raise RuntimeError("Unexpected release or FFXIV build")
    hashes = {}
    for sheet, metadata in release["sheets"].items():
        if not re.fullmatch(r"[a-z0-9_]+(?:/[a-z0-9_]+)*", sheet):
            raise RuntimeError(f"Invalid sheet name: {sheet}")
        for name in metadata["files"]:
            if name in hashes or not re.fullmatch(re.escape(sheet) + r"_[0-9]+_fr\.exd", name):
                raise RuntimeError(f"Invalid release member: {name}")
            sha = metadata["sha256"][name]
            if not re.fullmatch(r"[a-f0-9]{64}", sha):
                raise RuntimeError(f"Invalid checksum: {name}")
            hashes[name] = sha
    names = candidate.namelist()
    if len(names) != 7254 or set(names) != {"exd-manifest.json", *("exd/" + n for n in hashes)}:
        raise RuntimeError("Unexpected release inventory")
    return hashes


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("candidate", type=Path)
    parser.add_argument("--base", type=Path)
    parser.add_argument("--game-root", type=Path,
                        help="FFXIV installation directory containing game/")
    parser.add_argument("--build")
    parser.add_argument("--originals", type=Path, help="Require the verified original archive inventory")
    parser.add_argument("--castbar-axis", action="store_true",
                        help="Use Axis for the cast timer on the verified CastBar layout")
    parser.add_argument("--level-glyph", type=Path, metavar="ZIP",
                        help="Apply a build-specific Axis level glyph patch")
    parser.add_argument("--enable-guide-at-login", type=Path, metavar="CHARACTER_CONFIG_ROOT",
                        help="Enable the login guide in existing character profiles after installation")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--preflight-only", action="store_true",
                       help="Verify the candidate on temporary copies of the configured archives")
    modes.add_argument("--list-changes", action="store_true",
                       help="List changed EXD pages from the two manifests without accessing game archives")
    modes.add_argument("--write-delta", type=Path, metavar="ZIP",
                       help="Write a verified ZIP with only the pages changed from --base")
    args = parser.parse_args(argv)
    if (args.write_delta or args.list_changes) and args.base is None:
        parser.error("--base is required with --write-delta and --list-changes")
    if args.write_delta:
        count = write_delta(args.base, args.candidate, args.write_delta)
        print(json.dumps({"delta": str(args.write_delta), "changed_page_count": count,
                          "sha256": digest(args.write_delta)}, indent=2))
        return
    if args.list_changes:
        with ZipFile(args.base) as base, ZipFile(args.candidate) as candidate:
            _, _, changes = candidate_changes(base, candidate)
        print(json.dumps({"base": args.base.name, "candidate": args.candidate.name,
                          "changed_page_count": len(changes), "changed_pages": sorted(changes)},
                         indent=2))
        return
    if not args.build:
        parser.error("--build is required for installation and preflight")
    check_closed()
    if args.base is None:
        if not args.game_root or not args.castbar_axis or not args.level_glyph:
            parser.error("A full release requires --game-root, --castbar-axis and --level-glyph")
        expected_sha = ("e77e78c5213c46527b1bf9cdfb82ea027c7e61aee81c4107d0874d366868faf6" if args.originals
                        else "64d27b478c01c7185dbf42f6767963ae12f468217641535e6b7194e8f592f928")
        if digest(args.candidate) != expected_sha:
            raise RuntimeError("Release checksum mismatch")
    live = ((args.game_root / "game" / "sqpack" / "ffxiv") if args.game_root
            else Path(engine.settings_snapshot()["sqpack_dir"])).resolve(strict=True)
    version = live.parents[1] / "ffxivgame.ver"
    if version.read_text().strip() != args.build:
        raise RuntimeError("Unexpected game build")
    select_sqpack(live)
    if not engine.read_file("exd/root.exl") or not engine.read_file("exd/addon.exh"):
        raise RuntimeError("Cannot read this FFXIV installation")
    names = sorted(p.name for p in live.glob("0a0000.win32.*"))
    names += [textures.INDEX_NAME, textures.INDEX2_NAME]
    if args.level_glyph:
        names += [COMMON_INDEX, COMMON_INDEX + "2", "000000.win32.dat0"]
    add_castbar_font = False
    castbar_hash = None
    if args.castbar_axis:
        index, (_, dat_id, offset), _ = asset_location(live, textures.INDEX_NAME, CASTBAR_PATH)
        original = engine.extract_file(dat_id, offset, index)
        installed_hash = hashlib.sha256(original or b"").hexdigest()
        if installed_hash not in (CASTBAR_ORIGINAL_SHA256, CASTBAR_AXIS_SHA256):
            raise RuntimeError("Unexpected cast bar ULD")
        castbar_hash = CASTBAR_AXIS_SHA256
        add_castbar_font = installed_hash == CASTBAR_ORIGINAL_SHA256
        if add_castbar_font:
            names.append("060000.win32.dat0")
    originals = None
    if args.originals:
        manifest = json.loads(args.originals.read_text(encoding="utf-8-sig"))
        originals = manifest["sha256"]
        if manifest["build"] != args.build or set(names) != originals.keys():
            raise RuntimeError("Gli archivi differiscono dalla copia originale. Ripristina il gioco prima di aggiornare.")
        for name in names:
            path = live / name
            if path.is_symlink() or digest(path) != originals[name]:
                raise RuntimeError(f"Archivio già modificato: {name}. Ripristina il gioco prima di aggiornare.")
    if args.preflight_only:
        with TemporaryDirectory(prefix="ffxiv-candidate-") as temporary:
            stage = Path(temporary)
            for name in names:
                source = live / name
                expected = digest(source)
                shutil.copy2(source, stage / name)
                if digest(stage / name) != expected:
                    raise RuntimeError(f"Unverified temporary copy: {name}")
            target, change_count, ui_count = prepare_stage(stage, args.base, args.candidate)
            if add_castbar_font:
                patch_castbar_font(stage)
            elif castbar_hash:
                verify_castbar_font(live, castbar_hash)
            fonts = patch_level_fonts(stage, args.level_glyph, args.build) if args.level_glyph else {}
        print(json.dumps({"build": args.build, "candidate": args.candidate.name,
                          "candidate_sha256": digest(args.candidate), "preflight_only": True,
                          "pages_updated": change_count, "pages_verified": len(target),
                          "english_ui_paths_verified": ui_count, "castbar_sha256": castbar_hash,
                          "level_fonts_verified": len(fonts), "runtime_verified": False},
                         indent=2), flush=True)
        return
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    backup = PROJECT / "backups" / f"client-inject-{stamp}"
    stage = backup / "stage"
    stage.mkdir(parents=True)
    baseline_hashes = {}
    for name in names:
        source = live / name
        baseline_hashes[name] = digest(source)
        if originals is not None and baseline_hashes[name] != originals[name]:
            raise RuntimeError(f"Archivio cambiato durante la preparazione: {name}")
        shutil.copy2(source, backup / name)
        if digest(backup / name) != baseline_hashes[name]:
            raise RuntimeError(f"Unverified backup: {name}")
        shutil.copy2(backup / name, stage / name)
    (backup / "sha256.json").write_text(json.dumps(baseline_hashes, indent=2), encoding="utf8")
    target, change_count, ui_count = prepare_stage(stage, args.base, args.candidate)
    if add_castbar_font:
        patch_castbar_font(stage)
    fonts = patch_level_fonts(stage, args.level_glyph, args.build) if args.level_glyph else {}
    check_closed()
    if version.read_text().strip() != args.build or any(digest(live / n) != h for n, h in baseline_hashes.items()):
        raise RuntimeError("Installed archives changed during preparation")
    staged_hashes = {name: digest(stage / name) for name in names}
    changed_files = [name for name in names if staged_hashes[name] != baseline_hashes[name]]
    restore = {"build": args.build, "sqpack": str(live),
               "before": {name: baseline_hashes[name] for name in changed_files},
               "after": {name: staged_hashes[name] for name in changed_files}}
    (backup / "restore.json").write_text(json.dumps(restore, indent=2), encoding="utf8")
    replaced = []
    try:
        for name in changed_files:
            check_closed()
            replace_archive(stage / name, live / name)
            replaced.append(name)
        select_sqpack(live)
        verify_pages(target)
        if castbar_hash:
            verify_castbar_font(live, castbar_hash)
        if fonts:
            verify_level_fonts(live, fonts)
        verified = textures.plan(live)
        if verified["missing_index2"] or verified["already_redirected"] != ui_count:
            raise RuntimeError("Installed texture verification failed")
    except BaseException:
        for name in reversed(replaced):
            shutil.copy2(backup / name, stage / name)
            replace_archive(stage / name, live / name)
        raise
    report = {"build": args.build, "candidate": args.candidate.name,
              "candidate_sha256": digest(args.candidate), "pages_updated": change_count,
              "pages_verified": len(target), "english_ui_paths_verified": verified["already_redirected"],
              "backup": str(backup), "runtime_verified": False}
    if args.enable_guide_at_login is not None:
        report["guide_at_login"] = enable_guide_at_login(args.enable_guide_at_login, backup)
    if castbar_hash:
        report["castbar_sha256"] = castbar_hash
    if fonts:
        report["level_fonts_verified"] = len(fonts)
    shutil.rmtree(stage)
    history = PROJECT / "history"
    history.mkdir(exist_ok=True)
    (history / f"client-inject-{stamp}.json").write_text(json.dumps(report, indent=2), encoding="utf8")
    print(json.dumps(report, indent=2), flush=True)
    return report

if __name__ == "__main__":
    main()

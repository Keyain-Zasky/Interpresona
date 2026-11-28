"""Set the French slot in existing launcher preferences after installation."""

import ctypes
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile


def documents():
    path = ctypes.create_unicode_buffer(32768)
    if ctypes.windll.shell32.SHGetFolderPathW(None, 5, None, 0, path) != 0:
        raise OSError("Cartella Documenti non disponibile")
    return Path(path.value)


def replace_setting(path, original, updated, check_closed):
    if original == updated:
        return True
    with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        staged = Path(stream.name)
        stream.write(updated)
    try:
        check_closed()
        if path.read_bytes() != original:
            return False
        os.replace(staged, path)
        return path.read_bytes() == updated
    finally:
        staged.unlink(missing_ok=True)


def set_cfg_language(path, check_closed, value="3", expected=None):
    original = path.read_bytes()
    matches = list(re.finditer(rb"(?m)^Language[ \t]+([0-3])[ \t]*\r?$", original))
    if len(matches) != 1:
        return None
    match = matches[0]
    previous = match[1].decode("ascii")
    if expected is not None and previous != expected:
        return None
    updated = original[:match.start(1)] + value.encode("ascii") + original[match.end(1):]
    return previous if replace_setting(path, original, updated, check_closed) else None


def set_xivlauncher(path, game_root, check_closed, value="French", expected=None):
    original = path.read_bytes()
    settings = json.loads(original)
    configured = settings.get("GamePath") if isinstance(settings, dict) else None
    if not isinstance(configured, str) or Path(os.path.expandvars(configured)).resolve() != game_root:
        return None
    previous = settings.get("Language")
    if previous not in ("Japanese", "English", "German", "French"):
        return None
    if expected is not None and previous != expected:
        return None
    settings["Language"] = value
    updated = original if previous == value else (
        json.dumps(settings, ensure_ascii=False, indent=2).encode("utf-8") + b"\n"
    )
    return previous if replace_setting(path, original, updated, check_closed) else None


def preference_actions(game_root):
    actions = []
    if appdata := os.environ.get("APPDATA"):
        config = Path(appdata) / "XIVLauncher" / "launcherConfigV3.json"
        actions.append(("XIVLauncher", set_xivlauncher, (config, Path(game_root).resolve()),
                        "French", ("Japanese", "English", "German", "French")))
    try:
        config_root = documents() / "My Games" / "FINAL FANTASY XIV - A Realm Reborn"
    except OSError:
        pass
    else:
        actions.extend((
            ("launcher ufficiale", set_cfg_language, (config_root / "FFXIV_BOOT.cfg",), "3", "0123"),
            ("client FFXIV", set_cfg_language, (config_root / "FFXIV.cfg",), "3", "0123"),
        ))
    return actions


def activate_french(game_root, backup, check_closed):
    previous = {}
    for label, update, args, french, _ in preference_actions(game_root):
        try:
            check_closed()
            if (value := update(*args, check_closed, french)) is not None:
                previous[label] = value
        except (OSError, ValueError, RuntimeError):
            continue
    if previous:
        (backup / "launcher-language.json").write_text(json.dumps(previous), encoding="utf-8")
    return list(previous)


def restore_language(game_root, backup, check_closed):
    try:
        previous = json.loads((backup / "launcher-language.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    restored = []
    for label, update, args, french, valid in preference_actions(game_root):
        value = previous.get(label) if isinstance(previous, dict) else None
        if not isinstance(value, str) or value not in tuple(valid) or value == french:
            continue
        try:
            check_closed()
            if update(*args, check_closed, value, expected=french) is not None:
                restored.append(label)
        except (OSError, ValueError, RuntimeError):
            continue
    return restored

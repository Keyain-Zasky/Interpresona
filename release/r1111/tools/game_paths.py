"""Find Windows FFXIV installations without scanning entire drives."""

import json
import os
from pathlib import Path
import re
import winreg


def read_text(path):
    try:
        return path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        return ""


def steam_roots():
    keys = (
        (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", "SteamPath"),
        (winreg.HKEY_LOCAL_MACHINE, r"Software\Valve\Steam", "InstallPath"),
    )
    for hive, key, value in keys:
        for view in (winreg.KEY_WOW64_32KEY, winreg.KEY_WOW64_64KEY):
            try:
                with winreg.OpenKey(hive, key, 0, winreg.KEY_READ | view) as handle:
                    path, _ = winreg.QueryValueEx(handle, value)
                if isinstance(path, str) and path:
                    yield Path(path)
            except OSError:
                continue
    for name in ("ProgramFiles(x86)", "ProgramFiles"):
        if base := os.environ.get(name):
            yield Path(base) / "Steam"


def steam_games(roots):
    libraries = dict.fromkeys(roots)
    for root in tuple(libraries):
        config = read_text(root / "steamapps" / "libraryfolders.vdf")
        for value in re.findall(r'^\s*"path"\s+"([^"]+)"', config, re.MULTILINE | re.IGNORECASE):
            libraries[Path(value.replace("\\\\", "\\"))] = None
    for library in libraries:
        apps = library / "steamapps"
        for app_id in (39210, 312060):
            manifest = read_text(apps / f"appmanifest_{app_id}.acf")
            match = re.search(r'^\s*"installdir"\s+"([^"\\/:]+)"', manifest, re.MULTILINE | re.IGNORECASE)
            if match and match[1] not in (".", ".."):
                yield apps / "common" / match[1]
        yield apps / "common" / "FINAL FANTASY XIV Online"
        yield apps / "common" / "FINAL FANTASY XIV Online Free Trial"


def xivlauncher_game(appdata):
    config = read_text(appdata / "XIVLauncher" / "launcherConfigV3.json")
    try:
        settings = json.loads(config)
    except ValueError:
        return None
    path = settings.get("GamePath") if isinstance(settings, dict) else None
    return Path(os.path.expandvars(path)) if isinstance(path, str) and path.strip() else None


def discover():
    """Return validated paths with their launcher and installed build."""
    candidates = [("Steam", path) for path in steam_games(steam_roots())]
    if appdata := os.environ.get("APPDATA"):
        if path := xivlauncher_game(Path(appdata)):
            candidates.append(("XIVLauncher", path))
    found = {}
    for launcher, path in candidates:
        if not path.is_absolute():
            continue
        try:
            root = path.resolve()
            game = root / "game"
            build = read_text(game / "ffxivgame.ver").strip()
            if not build or not (game / "sqpack" / "ffxiv").is_dir():
                continue
        except OSError:
            continue
        key = os.path.normcase(str(root))
        if key in found:
            launchers, _, _ = found[key]
            launchers.add(launcher)
        else:
            found[key] = ({launcher}, root, build)
    return [(" / ".join(sorted(launchers)), root, build) for launchers, root, build in found.values()]

"""Safe EXH/EXD reader, compiler and hard injector for FFXIV SQPACK.

The important invariant is that compilation starts from the original EXD fixed
data.  CSV is a translation view; it is not treated as a complete replacement
for the binary schema.
"""

import binascii
import csv
import hashlib
import io
import json
import ntpath
import os
import posixpath
import re
import shutil
import struct
import subprocess
import time
import tempfile
import zlib
from contextlib import ExitStack
from pathlib import Path
from bundle_io import directory_lock, _replace_locked

PROJECT_DIR = os.path.abspath(os.environ.get(
    "INTERPRESONA_ENGINE_PROJECT_DIR",
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
))
# The Codex copy must never write CSV/EXD output into the original project.
RUNTIME_DIR = os.path.abspath(os.environ.get("INTERPRESONA_ENGINE_RUNTIME_DIR", os.path.join(PROJECT_DIR, "runtime")))
SETTINGS_PATH = os.path.join(PROJECT_DIR, "settings.json")
RUNTIME_SETTINGS_PATH = os.path.join(RUNTIME_DIR, "settings.json")
if os.name == "nt":
    _appdata = os.environ.get("APPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Roaming")
    USER_SETTINGS_PATH = os.path.join(_appdata, "Interpresona", "settings.json")
else:
    USER_SETTINGS_PATH = os.path.join(os.path.expanduser("~"), ".config", "ffxiv-zero-error-translator", "settings.json")


def _default_sqpack_dir(env=None, home=None, platform=None, isdir=None):
    """Return a conventional SQPACK candidate without binding to one account or install."""
    env = os.environ if env is None else env
    home = os.path.expanduser("~") if home is None else os.fspath(home)
    platform = os.name if platform is None else platform
    isdir = os.path.isdir if isdir is None else isdir
    pathmod = ntpath if platform == "nt" else posixpath
    steam_tail = ("Steam", "steamapps", "common", "FINAL FANTASY XIV Online",
                  "game", "sqpack", "ffxiv")

    if platform == "nt":
        roots = [env.get("ProgramFiles(x86)"), env.get("ProgramFiles")]
        roots = list(dict.fromkeys(root for root in roots if root))
        candidates = []
        for root in roots:
            candidates.append(pathmod.join(root, *steam_tail))
            candidates.append(pathmod.join(
                root, "SquareEnix", "FINAL FANTASY XIV - A Realm Reborn",
                "game", "sqpack", "ffxiv"))
        candidates.append(pathmod.join(home, "Games", *steam_tail))
        if not candidates:
            candidates.append(pathmod.join(r"C:\Program Files (x86)", *steam_tail))
    else:
        candidates = [pathmod.join(home, "Games", *steam_tail)]

    return next((path for path in candidates if isdir(path)), candidates[0])


DEFAULT_SQPACK_DIR = _default_sqpack_dir()
DEFAULT_GAME_DIR = str(Path(DEFAULT_SQPACK_DIR).parents[2])
DEFAULT_PROJECT_HOME = os.path.abspath(os.environ.get("INTERPRESONA_DATA_HOME", PROJECT_DIR))
DEFAULT_TEST_PATH = ""
DEFAULT_CSV_SOURCE_DIR = os.path.join(DEFAULT_PROJECT_HOME, "data", "csv", "current")
DEFAULT_WORKSPACE_DIR = os.path.join(DEFAULT_PROJECT_HOME, "runtime", "workspace")
DEFAULT_EXPORT_DIR = os.path.join(DEFAULT_PROJECT_HOME, "export")
DEFAULT_EXD_DIR = os.path.join(DEFAULT_PROJECT_HOME, "runtime", "exd")
CATALOG_FILE = os.path.abspath(os.environ.get("INTERPRESONA_ENGINE_CATALOG_FILE", os.path.join(PROJECT_DIR, "app", "ffxiv_sheets.txt")))
BUILTIN_SHEETS = (
    "addon", "lobby", "item", "quest", "eventtext", "weather", "customtalk",
    # Dialoghi Bozja richiamati da Sjeros e dagli ingressi del fronte.
    "custom/006/ctsmycentrance_00673",
    "custom/007/ctsmycentrancenormal_00705",
    "custom/007/ctsmycentrancehard_00706",
)
_SHEET_CATALOG_CACHE = None
_SHEET_CATALOG_CACHE_SIGNATURE = None
_INDEX_PATHS_CACHE = None
_INDEX_PATHS_CACHE_KEY = None
_INDEX_PATHS_CACHE_CHECKED_AT = 0.0
_INDEX_TABLE_CACHE = {}
_INDEX_ENTRIES_CACHE = {}
_INDEX2_ENTRIES_CACHE = {}
_TECHNICAL_COLUMN_CACHE = {}
_INDEX_CACHE_SIGNATURE = None
_INDEX_CACHE_CHECKED_AT = 0.0

# These columns are runtime identifiers even though their values look like
# ordinary lore terms.  They must never follow the Italian localisation.
FORCED_TECHNICAL_STRING_COLUMNS = {
    "aetheryte": frozenset({17}),
    "transport/aetheryte": frozenset({0}),
}


def _read_settings():
    paths = [USER_SETTINGS_PATH]
    if os.name == "nt":
        paths.append(os.path.join(os.path.expanduser("~"), ".config",
                                  "ffxiv-zero-error-translator", "settings.json"))
    paths.extend((SETTINGS_PATH, RUNTIME_SETTINGS_PATH))
    for path in paths:
        try:
            with open(path, encoding="utf-8") as handle:
                data = json.load(handle)
                if isinstance(data, dict):
                    return data
        except (OSError, json.JSONDecodeError):
            pass
    return {}


_saved_settings = _read_settings()
if os.name == "nt":
    # Old Linux settings must not be interpreted as drive-rooted C:\home paths.
    for _key, _value in list(_saved_settings.items()):
        if ((_key.endswith("_dir") or _key.endswith("_path") or _key == "project_home")
                and isinstance(_value, str)
                and _value.startswith("/") and not _value.startswith("//")):
            _saved_settings.pop(_key, None)


def _game_root_from_sqpack(path):
    path = Path(path).expanduser()
    if path.name.lower() == "ffxiv" and path.parent.name.lower() == "sqpack":
        return str(path.parent.parent.parent.resolve())
    if path.name.lower() == "sqpack" and (path / "ffxiv").exists():
        return str(path.parent.parent.resolve())
    return str(path.resolve())


def _sqpack_from_game_root(path):
    root = Path(path).expanduser().resolve()
    if (root / "0a0000.win32.index").is_file():
        return str(root)
    if root.name.lower() == "ffxiv" and root.parent.name.lower() == "sqpack":
        return str(root)
    if root.name.lower() == "sqpack":
        return str(root / "ffxiv")
    if root.name.lower() == "game":
        return str(root / "sqpack" / "ffxiv")
    return str(root / "game" / "sqpack" / "ffxiv")


def _legacy_project_home(settings):
    candidates = []
    for key, suffix in (("workspace_dir", ("runtime", "workspace")),
                        ("exd_dir", ("runtime", "exd")),
                        ("export_dir", ("export",))):
        value = settings.get(key)
        if isinstance(value, str) and value:
            candidate = Path(value).expanduser()
            for _ in suffix:
                candidate = candidate.parent
            candidates.append(os.path.abspath(candidate))
    if candidates and len(set(candidates)) == 1:
        return candidates[0]
    return DEFAULT_PROJECT_HOME


GAME_DIR = os.path.abspath(os.path.expanduser(_saved_settings.get(
    "game_dir", _game_root_from_sqpack(_saved_settings.get("sqpack_dir", DEFAULT_SQPACK_DIR)))))
PROJECT_HOME = os.path.abspath(os.path.expanduser(_saved_settings.get(
    "project_home", _legacy_project_home(_saved_settings))))
_legacy_csv_source = _saved_settings.get("csv_source_dir", "")
_default_csv_source = os.path.abspath(os.path.join(PROJECT_HOME, "data", "csv", "current"))
_legacy_test_path = (_legacy_csv_source if isinstance(_legacy_csv_source, str)
                     and _legacy_csv_source and os.path.abspath(os.path.expanduser(_legacy_csv_source)) != _default_csv_source else "")
_saved_test_path = _saved_settings.get("test_path", _legacy_test_path)
TEST_PATH = os.path.abspath(os.path.expanduser(_saved_test_path)) if _saved_test_path else ""
SQPACK_DIR = _sqpack_from_game_root(GAME_DIR)
CSV_SOURCE_DIR = os.path.join(PROJECT_HOME, "data", "csv", "current")
WORKSPACE_DIR = os.path.join(PROJECT_HOME, "runtime", "workspace")
EXPORT_DIR = os.path.join(PROJECT_HOME, "export")
EXD_DIR = os.path.join(PROJECT_HOME, "runtime", "exd")
BACKUP_DIR = os.path.join(PROJECT_HOME, "backups")
SQPACK_BACKUP_DIR = os.path.join(BACKUP_DIR, "sqpack")
INDEX_PATH = os.path.join(SQPACK_DIR, "0a0000.win32.index")
CATALOG_DIRS = tuple(dict.fromkeys((CSV_SOURCE_DIR, WORKSPACE_DIR)))
os.makedirs(CSV_SOURCE_DIR, exist_ok=True)
os.makedirs(WORKSPACE_DIR, exist_ok=True)
os.makedirs(EXPORT_DIR, exist_ok=True)
os.makedirs(EXD_DIR, exist_ok=True)
os.makedirs(BACKUP_DIR, exist_ok=True)


def settings_snapshot():
    sqpack_ok, sqpack_message, sqpack_index_count = _sqpack_status()
    return {"game_dir": GAME_DIR, "project_home": PROJECT_HOME, "test_path": TEST_PATH,
            "sqpack_dir": SQPACK_DIR, "csv_source_dir": CSV_SOURCE_DIR,
            "workspace_dir": WORKSPACE_DIR, "export_dir": EXPORT_DIR, "exd_dir": EXD_DIR,
            "backup_dir": BACKUP_DIR,
            "game_version": _game_version(),
            "sqpack_ok": sqpack_ok,
            "sqpack_message": sqpack_message,
            "sqpack_index_count": sqpack_index_count,
            "csv_source_ok": os.path.isdir(CSV_SOURCE_DIR),
            "workspace_ok": os.path.isdir(WORKSPACE_DIR),
            "export_ok": os.path.isdir(EXPORT_DIR) and os.access(EXPORT_DIR, os.W_OK),
            "exd_ok": os.path.isdir(EXD_DIR) and os.access(EXD_DIR, os.W_OK),
            "test_path_ok": bool(TEST_PATH and os.path.isdir(TEST_PATH))}


def apply_settings(values):
    global GAME_DIR, PROJECT_HOME, TEST_PATH, SQPACK_DIR, INDEX_PATH
    global CSV_SOURCE_DIR, WORKSPACE_DIR, EXPORT_DIR, EXD_DIR, BACKUP_DIR, SQPACK_BACKUP_DIR, CATALOG_DIRS
    def configured_path(key, current, *, optional=False):
        value = values.get(key, current)
        if optional and value == "":
            return ""
        if not isinstance(value, (str, os.PathLike)) or not os.fspath(value).strip():
            raise ValueError(f'Percorso obbligatorio: {key}')
        return os.path.abspath(os.path.expanduser(os.fspath(value).strip()))
    game = configured_path('game_dir', GAME_DIR)
    project_home = configured_path('project_home', PROJECT_HOME)
    test_path = configured_path('test_path', TEST_PATH, optional=True)
    sqpack = _sqpack_from_game_root(game)
    csv_source = os.path.join(project_home, "data", "csv", "current")
    workspace = os.path.join(project_home, "runtime", "workspace")
    export = os.path.join(project_home, "export")
    exd = os.path.join(project_home, "runtime", "exd")
    backup = os.path.join(project_home, "backups")
    sqpack_backup = os.path.join(backup, "sqpack")
    if test_path:
        os.makedirs(test_path, exist_ok=True)
    os.makedirs(csv_source, exist_ok=True)
    os.makedirs(workspace, exist_ok=True)
    os.makedirs(export, exist_ok=True)
    os.makedirs(exd, exist_ok=True)
    os.makedirs(backup, exist_ok=True)
    os.makedirs(sqpack_backup, exist_ok=True)
    os.makedirs(os.path.dirname(USER_SETTINGS_PATH), exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8',
                dir=os.path.dirname(USER_SETTINGS_PATH), prefix='.settings-', delete=False) as handle:
            temporary = handle.name
            json.dump({'game_dir': game, 'project_home': project_home,
                       'test_path': test_path}, handle, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, USER_SETTINGS_PATH)
        temporary = None
    finally:
        if temporary is not None:
            os.unlink(temporary)
    GAME_DIR, PROJECT_HOME, TEST_PATH = game, project_home, test_path
    SQPACK_DIR, CSV_SOURCE_DIR, WORKSPACE_DIR, EXPORT_DIR, EXD_DIR = sqpack, csv_source, workspace, export, exd
    BACKUP_DIR, SQPACK_BACKUP_DIR = backup, sqpack_backup
    INDEX_PATH = os.path.join(SQPACK_DIR, "0a0000.win32.index")
    CATALOG_DIRS = tuple(dict.fromkeys((CSV_SOURCE_DIR, WORKSPACE_DIR)))
    _invalidate_index_caches()
    return settings_snapshot()

TYPE_WIDTH = {0x00: 4, 0x01: 1, 0x02: 1, 0x03: 1, 0x04: 2,
              0x05: 2, 0x06: 4, 0x07: 4, 0x09: 4, 0x0B: 8}

def crc32_lower(value):
    return binascii.crc32(value.encode("utf-8").lower()) ^ 0xFFFFFFFF


def _normalise_game_file(file_name):
    """Return a safe path relative to ``exd/`` and its hash components.

    Retail EXD files are not all in ``exd/`` directly: custom dialogue is
    stored below paths such as ``exd/custom/006/...``.  The previous lookup
    hashed the complete relative path as the filename and therefore could
    never find those files.
    """
    value = str(file_name).replace("\\", "/").strip("/").lower()
    if value.startswith("exd/"):
        value = value[4:]
    value = "/".join(part for part in value.split("/") if part not in ("", "."))
    if not value or ".." in value.split("/"):
        raise ValueError(f"Percorso EXD non valido: {file_name}")
    if "/" in value:
        relative_folder, filename = value.rsplit("/", 1)
        folder = f"exd/{relative_folder}"
    else:
        filename = value
        folder = "exd"
    return value, folder, filename


def _index_paths(force=False):
    global _INDEX_PATHS_CACHE, _INDEX_PATHS_CACHE_KEY, _INDEX_PATHS_CACHE_CHECKED_AT
    now = time.monotonic()
    try:
        directory = os.path.abspath(SQPACK_DIR)
        directory_stat = os.stat(SQPACK_DIR)
        cache_key = (directory, directory_stat.st_mtime_ns)
    except OSError:
        directory = os.path.abspath(SQPACK_DIR)
        cache_key = (directory, None)
    if (not force and _INDEX_PATHS_CACHE is not None
            and cache_key == _INDEX_PATHS_CACHE_KEY
            and now - _INDEX_PATHS_CACHE_CHECKED_AT < 1.0):
        return list(_INDEX_PATHS_CACHE)

    paths = []
    try:
        for path in sorted(os.listdir(SQPACK_DIR)):
            if path.endswith(".win32.index"):
                candidate = os.path.join(SQPACK_DIR, path)
                if os.path.isfile(candidate):
                    paths.append(candidate)
    except OSError:
        pass
    if INDEX_PATH in paths:
        paths.remove(INDEX_PATH)
    result = [INDEX_PATH] + paths if os.path.isfile(INDEX_PATH) else paths
    _INDEX_PATHS_CACHE = tuple(result)
    _INDEX_PATHS_CACHE_KEY = cache_key
    _INDEX_PATHS_CACHE_CHECKED_AT = now
    return list(result)


def _index_signature(force=False):
    signature = []
    for path in _index_paths(force=force):
        try:
            stat = os.stat(path)
            signature.append((path, stat.st_size, stat.st_mtime_ns))
            index2_path = path.replace(".index", ".index2")
            stat2 = os.stat(index2_path)
            signature.append((index2_path, stat2.st_size, stat2.st_mtime_ns))
        except OSError:
            signature.append((path, None, None))
    return tuple(signature)


def _invalidate_index_caches(index_path=None):
    global _SHEET_CATALOG_CACHE, _SHEET_CATALOG_CACHE_SIGNATURE
    global _INDEX_PATHS_CACHE, _INDEX_PATHS_CACHE_KEY, _INDEX_PATHS_CACHE_CHECKED_AT
    global _INDEX_CACHE_SIGNATURE, _INDEX_CACHE_CHECKED_AT
    _INDEX_PATHS_CACHE = None
    _INDEX_PATHS_CACHE_KEY = None
    _INDEX_PATHS_CACHE_CHECKED_AT = 0.0
    if index_path is None:
        _INDEX_TABLE_CACHE.clear()
        _INDEX_ENTRIES_CACHE.clear()
        _INDEX2_ENTRIES_CACHE.clear()
        _TECHNICAL_COLUMN_CACHE.clear()
    else:
        _INDEX_TABLE_CACHE.pop(index_path, None)
        _INDEX_ENTRIES_CACHE.pop(index_path, None)
        _INDEX2_ENTRIES_CACHE.pop(index_path.replace(".index", ".index2"), None)
        _TECHNICAL_COLUMN_CACHE.clear()
    _SHEET_CATALOG_CACHE = None
    _SHEET_CATALOG_CACHE_SIGNATURE = None
    _INDEX_CACHE_SIGNATURE = None
    _INDEX_CACHE_CHECKED_AT = 0.0


def _ensure_index_cache_current(force=False):
    """Drop cached hashes when Steam replaces SqPack indexes after a patch."""
    global _INDEX_CACHE_SIGNATURE, _INDEX_CACHE_CHECKED_AT
    now = time.monotonic()
    if not force and now - _INDEX_CACHE_CHECKED_AT < 1.0:
        return
    signature = _index_signature(force=force)
    if _INDEX_CACHE_SIGNATURE is not None and signature != _INDEX_CACHE_SIGNATURE:
        _INDEX_TABLE_CACHE.clear()
        _INDEX_ENTRIES_CACHE.clear()
        _INDEX2_ENTRIES_CACHE.clear()
        _TECHNICAL_COLUMN_CACHE.clear()
        global _SHEET_CATALOG_CACHE, _SHEET_CATALOG_CACHE_SIGNATURE
        _SHEET_CATALOG_CACHE = None
        _SHEET_CATALOG_CACHE_SIGNATURE = None
    _INDEX_CACHE_SIGNATURE = signature
    _INDEX_CACHE_CHECKED_AT = now


def _dat_path(index_path, dat_id):
    """Resolve the DAT beside an index (including the ``.win32`` suffix)."""
    return os.path.join(SQPACK_DIR, os.path.basename(index_path).replace(".index", f".dat{dat_id}"))


def _index_table(index_path):
    cached = _INDEX_TABLE_CACHE.get(index_path)
    if cached is not None:
        return cached
    with open(index_path, "rb") as f:
        f.seek(1032)
        table_offset, table_size = struct.unpack("<II", f.read(8))
    cached = (table_offset, table_size)
    _INDEX_TABLE_CACHE[index_path] = cached
    return cached


def _index_entries(index_path):
    """Load one index once; repeated EXH checks must not rescan its bytes."""
    cached = _INDEX_ENTRIES_CACHE.get(index_path)
    if cached is not None:
        return cached
    table_offset, table_size = _index_table(index_path)
    entries = {}
    with open(index_path, "rb") as f:
        f.seek(table_offset)
        available = max(0, os.fstat(f.fileno()).st_size - table_offset)
        table = f.read(min(table_size, available) // 16 * 16)
        for index, (name_hash, folder_hash, raw_offset, _) in enumerate(
            struct.iter_unpack("<IIII", table[:len(table) // 16 * 16])
        ):
            if raw_offset and raw_offset != 0xFFFFFFFF:
                entries[(folder_hash, name_hash)] = (
                    table_offset + index * 16,
                    (raw_offset & 0x0F) >> 1, (raw_offset & 0xFFFFFFF0) * 8
                )
    _INDEX_ENTRIES_CACHE[index_path] = entries
    return entries


def _locate_file(file_name):
    """Return index path, entry position, DAT id and offset for an EXD path."""
    _ensure_index_cache_current()
    _, folder, filename = _normalise_game_file(file_name)
    wanted_name = crc32_lower(filename)
    wanted_folder = crc32_lower(folder)
    for index_path in _index_paths():
        try:
            entry = _index_entries(index_path).get((wanted_folder, wanted_name))
            if entry is not None:
                pos, dat_id, offset = entry
                return index_path, pos, dat_id, offset
        except (OSError, struct.error, ValueError):
            continue
    return None


def get_file_offset(file_name):
    located = _locate_file(file_name)
    return (located[2], located[3]) if located else (None, None)


def _sqpack_status():
    """Check for usable game data, rather than one hard-coded index filename."""
    index_paths = _index_paths()
    if not index_paths:
        return False, "Nessun indice SQPACK trovato: controlla la cartella di gioco.", 0
    if read_file("addon.exh") is None:
        index_names = ", ".join(Path(path).name for path in index_paths)
        has_exd_index = any(
            Path(path).name.lower() == "0a0000.win32.index"
            for path in index_paths
        )
        if not has_exd_index:
            return (
                False,
                "Lo Studio ha trovato questi indici SQPACK: "
                f"{index_names}. Non rileva l'indice della categoria EXD "
                "(0a0000.win32.index) e non riesce a leggere addon.exh. "
                "Questo controllo descrive solo i file visibili al parser nel percorso "
                "configurato: non stabilisce se il gioco possa avviarsi o se "
                "l'installazione sia completa. Verifica il percorso e la struttura degli "
                "archivi; non esportare o applicare la traduzione finche' le sheet non "
                "sono leggibili.",
                len(index_paths),
            )
        return (False,
                "Indici SQPACK presenti, ma lo Studio non riesce a leggere addon.exh "
                "dagli indici rilevati. Questo controllo non stabilisce se il gioco possa "
                "avviarsi o se l'installazione sia completa: segnala solo che l'estrattore "
                "non riesce a risolvere la sheet richiesta nel percorso configurato. "
                "Verifica il percorso di gioco e gli indici SQPACK. Non esportare o applicare "
                "la traduzione finche' lo Studio non riesce a leggere le sheet.",
                len(index_paths))
    return True, "Dati SQPACK riconosciuti.", len(index_paths)


def extract_file(dat_idx, offset, index_path=None):
    """Extract a type-2 SQPACK entry and reject truncated/corrupt entries."""
    if dat_idx is None or offset is None:
        return None
    path = _dat_path(index_path or INDEX_PATH, dat_idx)
    try:
        with open(path, "rb") as dat:
            dat.seek(offset)
            header = dat.read(12)
            if len(header) != 12:
                return None
            header_len, entry_type, expected_size = struct.unpack("<III", header)
            if entry_type != 2 or header_len < 24 or header_len % 8:
                return None
            dat.seek(offset + 0x14)
            raw = dat.read(4)
            if len(raw) != 4:
                return None
            block_count = struct.unpack("<I", raw)[0]
            dat.seek(offset + 0x18)
            infos = [struct.unpack("<IHH", dat.read(8)) for _ in range(block_count)]
            result = bytearray()
            for block_offset, _, _ in infos:
                dat.seek(offset + header_len + block_offset)
                bh = dat.read(16)
                if len(bh) != 16:
                    return None
                _, _, compressed_size, uncompressed_size = struct.unpack("<IIII", bh)
                compressed = dat.read(compressed_size)
                if len(compressed) != compressed_size:
                    return None
                if compressed_size >= 32000 or compressed_size >= uncompressed_size:
                    result.extend(compressed[:uncompressed_size])
                else:
                    try:
                        if compressed[:2] in (b"\x78\x9c", b"\x78\xda", b"\x78\x01"):
                            result.extend(zlib.decompress(compressed))
                        else:
                            result.extend(zlib.decompress(compressed, -15))
                    except zlib.error:
                        return None
            if len(result) != expected_size:
                return None
            return result
    except (OSError, struct.error):
        return None


def read_file(file_name):
    located = _locate_file(file_name)
    if not located:
        return None
    index_path, _, dat_idx, offset = located
    return extract_file(dat_idx, offset, index_path)


def _root_sheet_names():
    root = read_file("root.exl")
    if not root:
        raise ValueError("root.exl non trovato negli SQPACK")
    names = []
    for line in root.decode("utf-8-sig", errors="strict").splitlines():
        line = line.strip()
        if not line or line.startswith("EXLT"):
            continue
        name = line.split(",", 1)[0].strip().lower()
        if name:
            names.append(name)
    if not names:
        raise ValueError("root.exl non contiene alcun foglio")
    return list(dict.fromkeys(names))


def available_exh_names():
    """Return known sheet names that actually exist in the current SQPACK.

    SQPACK stores hashes, not path strings, so a complete human-readable list
    requires an external sheet-name catalogue.  We combine the UI defaults,
    local rawexd catalogues and existing workspaces, then verify each EXH hash.
    """
    _ensure_index_cache_current(force=True)
    candidates = set(BUILTIN_SHEETS)
    # root.exl is the authoritative sheet catalogue for the installed patch.
    # The bundled text file is only a fallback for incomplete/old installs.
    try:
        candidates.update(_root_sheet_names())
    except (OSError, UnicodeDecodeError, ValueError):
        pass
    try:
        with open(CATALOG_FILE, encoding="utf-8") as catalog:
            candidates.update(line.strip().lower() for line in catalog
                              if line.strip() and not line.startswith("#"))
    except OSError:
        pass
    for directory in CATALOG_DIRS:
        try:
            for root, _, files in os.walk(directory):
                for filename in files:
                    relative = os.path.relpath(os.path.join(root, filename), directory)
                    stem, ext = os.path.splitext(relative)
                    if ext.lower() in (".csv", ".exh") and stem:
                        candidates.add(stem.replace(os.sep, "/").lower())
        except OSError:
            continue
    return sorted(name for name in candidates if get_file_offset(name + ".exh")[0] is not None)


def sheet_catalog():
    """Build the UI catalog with schema metadata, cached for the process."""
    global _SHEET_CATALOG_CACHE, _SHEET_CATALOG_CACHE_SIGNATURE
    _ensure_index_cache_current(force=True)
    signature = _INDEX_CACHE_SIGNATURE
    if _SHEET_CATALOG_CACHE is not None and _SHEET_CATALOG_CACHE_SIGNATURE == signature:
        return _SHEET_CATALOG_CACHE
    catalog = []
    for name in available_exh_names():
        try:
            schema = parse_exh(read_file(name + ".exh"))
            has_text = any(typ == 0 for typ, _ in schema["columns"])
            if not has_text:
                continue
            category = translation_category(name)
            catalog.append({"name": name, "category": category,
                            "variant": schema["variant"],
                            "pages": schema["page_count"],
                            "columns": schema["column_count"],
                            "rows": struct.unpack(">I", read_file(name + ".exh")[20:24])[0],
                            "has_text": has_text})
        except (ValueError, struct.error, TypeError):
            continue
    _SHEET_CATALOG_CACHE = catalog
    _SHEET_CATALOG_CACHE_SIGNATURE = signature
    return catalog


def translation_category(name):
    """Human-oriented translation groups, applied only to text-bearing EXH."""
    n = name.lower()
    if n.startswith("custom/"):
        return "Dialoghi"
    rules = (
        ("Interfaccia", ("addon", "lobby", "hud", "uicolor", "uiconst", "uilookup", "loading", "chatbubble")),
        ("GUI", ("ui", "menu", "guide", "howto", "tutorial", "tooltip", "command", "log", "status", "icon", "pointmenu", "window")),
        ("Dialoghi", ("talk", "text", "story", "cutscene", "subtitle", "dialog", "yell", "scenario", "event", "battle")),
        ("Oggetti", ("item", "weapon", "armor", "equip", "materia", "recipe", "furniture", "housing", "mount", "minion", "ornament", "stain", "treasure", "shop", "food")),
        ("Missioni", ("quest", "journal", "leve", "achievement", "fate", "hunt", "challenge", "guildorder", "duty")),
        ("Personaggi e NPC", ("npc", "chara", "character", "resident", "race", "tribe", "classjob", "companion", "emote", "face")),
        ("Mondo e luoghi", ("place", "territory", "map", "zone", "weather", "world", "aetheryte", "town", "region")),
    )
    for category, prefixes in rules:
        if any(token in n for token in prefixes):
            return category
    return "Sistema"


def parse_exh(data):
    if not data or data[:4] != b"EXHF" or len(data) < 32:
        raise ValueError("EXH non valido")
    row_size, column_count, page_count, language_count = struct.unpack(">HHHH", data[6:14])
    # EXHF: 0x10 is an unknown byte; ExcelVariant is at 0x11
    # (1 = Default/flat, 2 = Subrows). See Lumina's ExcelHeaderHeader.
    variant = data[17]
    required = 32 + column_count * 4 + page_count * 8 + language_count * 2
    if len(data) < required or row_size == 0:
        raise ValueError("EXH troncato o con dimensione riga nulla")
    if variant not in (1, 2):
        raise ValueError(f"Variant EXH non supportata: {variant}")
    columns = [struct.unpack(">HH", data[32 + i * 4:36 + i * 4])
               for i in range(column_count)]
    page_base = 32 + column_count * 4
    pages = [struct.unpack(">II", data[page_base + i * 8:page_base + i * 8 + 8])
             for i in range(page_count)]
    return {"row_size": row_size, "column_count": column_count,
            "page_count": page_count, "language_count": language_count,
            "variant": variant, "columns": columns, "pages": pages}


def _row_records(exd, schema):
    if not exd or exd[:4] != b"EXDF" or len(exd) < 32:
        raise ValueError("EXD non valido")
    index_size, _ = struct.unpack(">II", exd[8:16])
    if 32 + index_size > len(exd) or index_size % 8:
        raise ValueError("Indice EXD non valido")
    records = []
    variant = schema["variant"]
    row_size = schema["row_size"]
    for pos in range(32, 32 + index_size, 8):
        row_id, row_offset = struct.unpack(">II", exd[pos:pos + 8])
        if row_offset < 32 + index_size or row_offset + 6 > len(exd):
            raise ValueError("Offset riga EXD non valido")
        payload_size, sub_count = struct.unpack(">IH", exd[row_offset:row_offset + 6])
        end = row_offset + 6 + payload_size
        if end > len(exd):
            raise ValueError("Riga EXD oltre la fine del file")
        cursor = row_offset + 6
        minimum = sub_count * (row_size + (2 if variant == 2 else 0))
        if payload_size < minimum:
            raise ValueError("Payload EXD più corto dei fixed data dichiarati")
        subs = []
        for sub_index in range(sub_count):
            sub_id = None
            if variant == 2:
                sub_id = struct.unpack(">H", exd[cursor:cursor + 2])[0]
                cursor += 2
            fixed = bytes(exd[cursor:cursor + row_size])
            if len(fixed) != row_size:
                raise ValueError("Fixed data EXD troncato")
            subs.append({"sub_id": sub_id, "index": sub_index,
                         "fixed": fixed})
            cursor += row_size
        pool_start = cursor
        records.append({"row_id": row_id, "offset": row_offset,
                        "payload_size": payload_size, "sub_count": sub_count,
                        "subs": subs, "pool_start": pool_start,
                        "pool_end": end})
    return records


def _field_width(columns, index, row_size):
    typ = columns[index][0]
    if typ in TYPE_WIDTH:
        return TYPE_WIDTH[typ]
    start = columns[index][1]
    # EXH columns are not guaranteed to be ordered by their byte offset.
    # Looking only at later definitions can cross an intervening string
    # pointer and overwrite it (Perform's 0x0B field exposed this case).
    following = [off for _, off in columns if off > start]
    return max(1, min(following + [row_size]) - start)


def _decode_value(fixed, columns, index):
    typ, offset = columns[index]
    width = _field_width(columns, index, len(fixed))
    raw = fixed[offset:offset + width]
    if typ == 0x00:
        return None
    if typ == 0x01 or 0x19 <= typ <= 0x20:
        return str(bool(raw[0] & (1 << (typ - 0x19))) if typ >= 0x19 else bool(raw[0]))
    formats = {0x02: ">b", 0x03: ">B", 0x04: ">h", 0x05: ">H",
               0x06: ">i", 0x07: ">I", 0x09: ">f"}
    if typ in formats:
        return str(struct.unpack(formats[typ], raw[:TYPE_WIDTH[typ]])[0])
    return "@HEX:" + raw.hex().upper()


def _read_tag(data, start):
    """Return (tag bytes, next position), or None for an invalid control."""
    if start + 3 > len(data) or data[start] != 2:
        return None
    pos = start + 2
    marker = data[pos]
    pos += 1
    if 0 < marker < 0xD0:
        length = marker - 1
    elif 0xF0 <= marker <= 0xFE:
        # The encoded integer is the BODY size, excluding the terminator.
        # Sparse masks are legal too (not only F0/F2/FA/FE).
        mask = (marker + 1) & 15
        length = 0
        for bit in (3, 2, 1, 0):
            if mask & (1 << bit):
                if pos >= len(data):
                    return None
                length |= data[pos] << (8 * bit)
                pos += 1
    else:
        return None
    end = pos + length + 1
    if end > len(data) or end <= start or data[end - 1] != 3:
        return None
    return bytes(data[start:end]), end


def parse_sestring(buffer, start_idx, tag_dict, tag_reverse, counter):
    out = []
    idx = start_idx
    while idx < len(buffer) and buffer[idx] != 0:
        if buffer[idx] == 2:
            parsed = _read_tag(buffer, idx)
            if parsed:
                tag, idx = parsed
            else:
                end = buffer.find(b"\x00", idx)
                end = len(buffer) if end < 0 else end
                tag, idx = bytes(buffer[idx:end]), end
            key = tag.hex().upper()
            if key not in tag_reverse:
                tag_reverse[key] = counter[0]
                tag_dict[str(counter[0])] = key
                counter[0] += 1
            out.append("{" + str(tag_reverse[key]) + "}")
        else:
            end = idx
            while end < len(buffer) and buffer[end] not in (0, 2):
                end += 1
            try:
                out.append(bytes(buffer[idx:end]).decode("utf-8"))
            except UnicodeDecodeError:
                raw = bytes(buffer[idx:end])
                key = raw.hex().upper()
                if key not in tag_reverse:
                    tag_reverse[key] = counter[0]
                    tag_dict[str(counter[0])] = key
                    counter[0] += 1
                out.append("{" + str(tag_reverse[key]) + "}")
            idx = end
    return "".join(out)


def _string_value(exd, record, fixed, columns, index, tags, reverse, counter):
    offset = columns[index][1]
    relative = struct.unpack(">I", fixed[offset:offset + 4])[0]
    return parse_sestring(exd, record["pool_start"] + relative,
                          tags, reverse, counter)


def _raw_string(exd, record, fixed, columns, index):
    """Return the original NUL-terminated SeString bytes unchanged."""
    offset = columns[index][1]
    relative = struct.unpack(">I", fixed[offset:offset + 4])[0]
    start = record["pool_start"] + relative
    if start < record["pool_start"] or start >= record["pool_end"]:
        raise ValueError("Offset stringa EXD fuori dal pool della riga")
    end = exd.find(b"\x00", start, record["pool_end"])
    return bytes(exd[start:record["pool_end"] if end < 0 else end + 1])


def get_tags_dict_path(exh_name):
    return os.path.join(WORKSPACE_DIR, f"{exh_name}_tags.json")


def get_meta_path(exh_name):
    return os.path.join(WORKSPACE_DIR, f"{exh_name}_meta.json")


SUPPORTED_SOURCE_LANGUAGES = frozenset({"en", "fr", "de", "ja"})


def _page_files(name, schema, language="en"):
    language = str(language).lower()
    if language not in SUPPORTED_SOURCE_LANGUAGES:
        raise ValueError(f"Lingua EXD non supportata: {language}")
    result = []
    for start_id, row_count in schema["pages"]:
        candidates = [f"{name}_{start_id}_{language}.exd", f"{name}_{start_id}.exd"]
        for candidate in candidates:
            data = read_file(candidate)
            if data:
                result.append((start_id, row_count, candidate, data))
                break
        else:
            raise ValueError(
                f"Pagina EXD {name}_{start_id} lingua {language}/neutra mancante nella patch corrente"
            )
    return result


_SOURCE_BASELINE_CACHE = {}
_SOURCE_BASELINE_META_CACHE = {}


def _current_source_baseline():
    """Load the newest paired baseline for the installed build, fail closed."""
    root = Path(EXPORT_DIR).resolve()
    build = _game_version()
    manifests = sorted(root.glob("export-*/source-baselines/baseline-manifest.json"),
                       key=lambda path: path.parent.parent.name, reverse=True)
    if not manifests:
        raise ValueError(f"Baseline EN/FR assente per il build {build}; riesportare entrambe le lingue.")
    path = manifests[0]
    if path.is_symlink() or not path.resolve().is_relative_to(root):
        raise ValueError("Percorso dell'ultimo manifest baseline non sicuro.")
    stat = path.stat()
    signature = (str(path.resolve()), stat.st_mtime_ns, stat.st_size)
    cached = _SOURCE_BASELINE_CACHE.get(signature)
    if cached is not None and cached[2] == build:
        return cached
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("L'ultimo manifest baseline EN/FR non è leggibile; riesportare entrambe le lingue.") from exc
    if report.get("kind") != "ffxiv-localized-source-baseline" or report.get("game_version") != build:
        raise ValueError(
            f"L'ultimo baseline appartiene a {report.get('game_version')}, non al build {build}; riesportare."
        )
    sheet_count = report.get("sheet_count")
    completed = report.get("completed_sheet_counts")
    files = report.get("files")
    if (report.get("status") != "complete" or report.get("languages") != ["en", "fr"]
            or type(sheet_count) is not int or sheet_count <= 0
            or completed != {"en": sheet_count, "fr": sheet_count}
            or not isinstance(files, list) or len(files) != sheet_count * 6):
        raise ValueError("Baseline EN/FR più recente incompleto o con manifest non valido.")
    indexed = {}
    language_counts = {"en": 0, "fr": 0}
    for item in files:
        if (not isinstance(item, dict) or set(item) != {"path", "bytes", "sha256"}
                or not isinstance(item["path"], str)
                or item["path"] in indexed
                or type(item["bytes"]) is not int or item["bytes"] < 0
                or not isinstance(item["sha256"], str)
                or not re.fullmatch(r"[0-9a-f]{64}", item["sha256"])
                or Path(item["path"]).is_absolute()
                or ".." in Path(item["path"]).parts):
            raise ValueError("Entry file non valido o duplicato nel manifest baseline.")
        indexed[item["path"]] = item
        language = item["path"].split("/", 1)[0]
        if language in language_counts:
            language_counts[language] += 1
    if language_counts != {"en": sheet_count * 3, "fr": sheet_count * 3}:
        raise ValueError("Il manifest baseline non contiene tre artefatti per foglio e lingua.")
    baseline_sheets = {
        relative[len(language) + 1:-len(f"_original_{language}_meta.json")]
        for relative in indexed
        for language in ("en", "fr")
        if relative.startswith(f"{language}/")
        and relative.endswith(f"_original_{language}_meta.json")
    }
    catalog_sheets = {
        item["name"] for item in sheet_catalog()
        if item.get("has_text") and isinstance(item.get("name"), str)
    }
    if baseline_sheets != catalog_sheets or sheet_count != len(catalog_sheets):
        missing = len(catalog_sheets - baseline_sheets)
        unexpected = len(baseline_sheets - catalog_sheets)
        raise ValueError(
            f"Baseline non copre il catalogo EXH testuale corrente: {missing} mancanti, {unexpected} inattesi."
        )
    result = (path.parent.resolve(), indexed, build)
    _SOURCE_BASELINE_CACHE.clear()
    _SOURCE_BASELINE_CACHE[signature] = result
    return result


def _verified_baseline_meta(baseline_root, entries, build, sheet, language):
    relative = f"{language}/{sheet}_original_{language}_meta.json"
    item = entries.get(relative)
    if item is None:
        raise ValueError(f"Metadati baseline mancanti: {relative}")
    path = baseline_root / relative
    resolved = path.resolve()
    if path.is_symlink() or not resolved.is_relative_to(baseline_root):
        raise ValueError("Percorso metadati baseline non sicuro.")
    stat = path.stat()
    signature = (str(resolved), stat.st_mtime_ns, stat.st_size, item["sha256"])
    metadata = _SOURCE_BASELINE_META_CACHE.get(signature)
    if metadata is None:
        raw = path.read_bytes()
        if len(raw) != item["bytes"] or hashlib.sha256(raw).hexdigest() != item["sha256"]:
            raise ValueError(f"Checksum metadati baseline non valido: {relative}")
        loaded = json.loads(raw.decode("utf-8"))
        metadata = {key: loaded.get(key) for key in
                    ("game_version", "source_language", "schema", "source_sha256")}
        _SOURCE_BASELINE_META_CACHE[signature] = metadata
    if metadata.get("game_version") != build or metadata.get("source_language") != language:
        raise ValueError(f"Provenienza metadati baseline non valida: {relative}")
    return metadata


def _verify_paired_source_baseline(name, schema, english_pages, french_pages):
    """Prove that both live locale page sets match this build's saved baseline."""
    baseline_root, entries, build = _current_source_baseline()
    for language, pages in (("en", english_pages), ("fr", french_pages)):
        metadata = _verified_baseline_meta(baseline_root, entries, build, name, language)
        saved_schema = metadata.get("schema")
        if not isinstance(saved_schema, dict) or any(
                json.dumps(saved_schema.get(field)) != json.dumps(schema.get(field))
                for field in ("variant", "row_size", "columns")):
            raise ValueError(f"Schema {language.upper()} diverso dal baseline: {name}.")
        expected = metadata.get("source_sha256")
        if not isinstance(expected, dict) or set(expected) != {page[2] for page in pages}:
            raise ValueError(f"Pagine {language.upper()} diverse dal baseline: {name}.")
        for _, _, filename, raw in pages:
            if hashlib.sha256(raw).hexdigest() != expected.get(filename):
                raise ValueError(
                    f"Pagina {language.upper()} non corrisponde al baseline del build {build}: {filename}."
                )


def latest_export_dir():
    """Return the newest timestamped export session, or the legacy export root."""
    root = Path(EXPORT_DIR)
    sessions = [path for path in root.glob("export-*") if path.is_dir()
                and any(csv_path.is_file() and "source-baselines" not in csv_path.relative_to(path).parts
                        for csv_path in path.rglob("*.csv"))]
    return str(max(sessions, key=lambda path: path.name)) if sessions else str(root)


def export_exh(exh_name, output_dir=None, *, language="en", original_label=False):
    name = exh_name.lower().replace(".exh", "")
    if not re.fullmatch(r"[a-z0-9_]+(?:/[a-z0-9_]+)*", name):
        return {"error": f"Nome EXH non valido: {exh_name}"}
    language = str(language).lower()
    if language not in SUPPORTED_SOURCE_LANGUAGES:
        return {"error": f"Lingua EXD non supportata: {language}"}
    exh = read_file(f"{name}.exh")
    if not exh:
        return {"error": f"File {name}.exh non trovato nell'indice."}
    try:
        schema = parse_exh(exh)
        pages = _page_files(name, schema, language)
        tags, reverse, counter, rows, meta = {}, {}, [1], [], []
        for _, _, file_name, exd in pages:
            records = _row_records(exd, schema)
            for record in records:
                for sub in record["subs"]:
                    values = [record["row_id"]]
                    if schema["variant"] == 2:
                        values.append(sub["sub_id"])
                    for col_index, (typ, _) in enumerate(schema["columns"]):
                        if typ == 0:
                            values.append(_string_value(exd, record, sub["fixed"], schema["columns"], col_index, tags, reverse, counter))
                        else:
                            values.append(_decode_value(sub["fixed"], schema["columns"], col_index))
                    rows.append(values)
                    meta.append({"file": file_name, "row_id": record["row_id"],
                                 "sub_id": sub["sub_id"], "fixed": sub["fixed"].hex().upper()})
        destination = os.path.abspath(output_dir or EXPORT_DIR)
        label = f"_original_{language}" if original_label else ""
        output_csv = os.path.join(destination, f"{name}{label}.csv")
        os.makedirs(os.path.dirname(output_csv), exist_ok=True)
        with open(output_csv, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            header = ["RowID"] + (["SubrowID"] if schema["variant"] == 2 else []) + [f"Col_{i}" for i in range(schema["column_count"])]
            writer.writerow(header); writer.writerows(rows)
        with open(os.path.join(destination, f"{name}{label}_tags.json"), "w", encoding="utf-8") as f: json.dump(tags, f, indent=2)
        with open(os.path.join(destination, f"{name}{label}_meta.json"), "w", encoding="utf-8") as f:
            json.dump({"schema": schema, "rows": meta, "source_language": language,
                       "game_version": _game_version(),
                       "source_sha256": {page: hashlib.sha256(raw).hexdigest()
                                         for _, _, page, raw in pages}}, f, indent=2)
        return {"success": True, "rows": len(rows), "tags": len(tags), "file": output_csv,
                "export_dir": destination, "pages": len(pages), "variant": schema["variant"],
                "language": language, "source_language": language}
    except (ValueError, struct.error, OSError) as exc:
        return {"error": f"Errore EXH/EXD durante l'estrazione: {exc}"}


def compile_sestring(text, tag_dict):
    if not text:
        return bytearray(b"\x00")
    out = bytearray()
    for part in re.split(r"(\{[0-9]+\})", text):
        if re.fullmatch(r"\{[0-9]+\}", part) and part[1:-1] in tag_dict:
            out.extend(bytes.fromhex(tag_dict[part[1:-1]]))
        else:
            out.extend(part.encode("utf-8"))
    out.append(0)
    return out


_NBSP_BEFORE_PUNCT = re.compile(r"\{([0-9]+)\}(?=[?!:;])")


def _drop_nbsp_before_punctuation(text, tag_dict):
    """Italian typography: no space before ? ! : ; (the French NBSP is dropped).

    Only NonBreakingSpace payloads (macro 0x1D, presentation-only) are removed;
    every other tag stays. Applied to translated FR-anchored cells only.
    """
    def repl(match):
        payload = str(tag_dict.get(match.group(1), "")).upper()
        return "" if payload.startswith("021D") else match.group(0)
    return _NBSP_BEFORE_PUNCT.sub(repl, text) if text else text


SKIP_REASON_CODES = frozenset({
    "placeholder_multiset_mismatch",
    "unresolvable_placeholder",
    "opaque_payload_invalid",
    "opaque_payload_unsupported",
    "opaque_payload_mismatch",
    "unresolved_tag_structure",
    "semantic_tags_unalignable",
    "duplicate_semantic_ambiguous",
    "frnoun_blocked",
    # Italian Attributive program (italian_attributive_overlay), setting off by default.
    "frnoun_unclassified_ref",
    "frnoun_dynamic_uncovered",
    "frnoun_unreviewed",
    "noun_locale_lookup",
    "grammar_particle_lookup",
    "ordinal_lookup",
    "levelpos_lookup",
    "embedded_text_differs",
    "embedded_text_unreviewed",
    "ambiguous_target_payload",
    "placeholder_policy_violation",
    "unclassified",
})

OVERLAY_MODES = ("strict", "incremental")

# Dependency recorded for FrNoun skips: the cell stays French until the
# Italian Attributive program can render the noun. Deliberately NOT a
# required_sheets/lookup_dependencies record (that closure gates inject).
FRNOUN_DEFERRED_DEPENDENCY = {"sheet": "attributive", "macro": "FrNoun",
                              "program": "italian_attributive"}

_OPAQUE_PASSTHROUGH_CODES = frozenset({0x17, 0x18, 0x1B, 0x1C})
_PRESENTATION_ONLY_CODES = frozenset({"0x10", "0x16", "0x19", "0x1a", "0x1d", "0x1f", "0x48", "0x49"})
# Codes whose rendering reads locale-specific text or grammar in the client.
_LOCALE_LOOKUP_CODES = frozenset({"0xd", "0xe", "0x30", "0x31", "0x32", "0x33", "0x34",
                                  "0x51", "0x61"})


class OverlaySkip(ValueError):
    """A cell the FR overlay leaves untouched, with a typed reason.

    ``str(exc)`` is unchanged from the historic ValueError messages; callers
    that catch ValueError keep working. ``reason_code`` belongs to
    ``SKIP_REASON_CODES``; ``macros`` names the blocking macros, if any;
    ``dependency`` is a deferred (non-gating) dependency such as Attributive.
    """

    def __init__(self, message, reason_code="unclassified", *, macros=(), dependency=None):
        super().__init__(message)
        self.reason_code = reason_code if reason_code in SKIP_REASON_CODES else "unclassified"
        self.macros = tuple(macros)
        self.dependency = dict(dependency) if isinstance(dependency, dict) else None


def _locale_lookup_skip_reason(locale_codes):
    """Map the locale lookup codes of a payload to (reason_code, macros, dependency)."""
    from server_tools.tag_context import NAMES

    codes = set(locale_codes)
    macros = tuple(NAMES.get(int(code, 16), code) for code in
                   sorted(codes, key=lambda value: int(value, 16)))
    if "0x33" in codes:
        return "frnoun_blocked", macros, dict(FRNOUN_DEFERRED_DEPENDENCY)
    if codes & {"0x30", "0x31", "0x32", "0x34"}:
        return "noun_locale_lookup", macros, None
    if codes & {"0xd", "0xe"}:
        return "grammar_particle_lookup", macros, None
    if "0x51" in codes:
        return "ordinal_lookup", macros, None
    if "0x61" in codes:
        return "levelpos_lookup", macros, None
    return "unclassified", macros, None


def _frnoun_references(payload_hex):
    """``(sheet name, RowID)`` of every FrNoun macro in one payload.

    The sheet name is None unless it is a literal string; the RowID is None
    unless it is a literal integer (a dynamic RowID).
    """
    from server_tools.tag_context import describe

    references = []

    def visit(node):
        if isinstance(node, dict):
            args = node.get("args")
            if node.get("code") == "0x33" and isinstance(args, list):
                parts = args[0].get("string") if args and isinstance(args[0], dict) else None
                sheet = ("".join(part["text"] for part in parts)
                         if isinstance(parts, list) and parts and all(
                             isinstance(part, dict) and set(part) == {"text"}
                             and isinstance(part["text"], str) for part in parts) else None)
                row = (args[2].get("integer") if len(args) > 2 and isinstance(args[2], dict)
                       and type(args[2].get("integer")) is int else None)
                references.append((sheet, row))
            for value in node.values():
                visit(value)
        elif isinstance(node, list):
            for value in node:
                visit(value)

    visit(describe(payload_hex).get("tree"))
    return references


# (stamp of the noun-classes files and noun CSVs, gate state) of the last load.
_FRNOUN_PROGRAM_CACHE = {}


def _frnoun_checker():
    """FrNoun gate of FR_NOUN_ITALIAN_ATTRIBUTIVE_PLAN.md (F5), or None when off.

    On only with ``runtime/noun-classes/italian_attributive.json``, like the
    selectors of ``_italian_attributive_overlay``. Returns
    ``checker(sheet, row_id, sub_id, column, text)``, which gives the gate of
    one cell for ``_fr_anchored_cell_guard``: a callable taking the FrNoun
    payloads of the cell and returning ``(reason_code, sheets)``, a skip code
    or None and the lookup sheets the cell depends on. Besides coverage, the
    Italian text must match its record in ``frnoun-reviewed.csv``
    (``frnoun_unreviewed`` otherwise). The ledger, its stale rows against the
    workspace CSVs, the certificate and the QA records are reloaded whenever
    one of those files changes.
    """
    import italian_attributive_overlay as overlay

    directory = Path(WORKSPACE_DIR).parent / "noun-classes"
    if not (directory / overlay.SWITCH_FILE).is_file():
        return None

    def stamp(path):
        try:
            stat = path.stat()
        except FileNotFoundError:
            return (path.name, None, None)
        return (path.name, stat.st_size, stat.st_mtime_ns)

    key = (str(directory.resolve()),
           tuple(stamp(path) for path in sorted(directory.glob("*.json*"))),
           stamp(directory / overlay.REVIEW_FILE),
           tuple(stamp(Path(WORKSPACE_DIR) / f"{sheet}.csv")
                 for sheet in sorted(overlay.NOUN_SHEET_NAMES)))
    cached = _FRNOUN_PROGRAM_CACHE.get("state")
    if cached is None or cached[0] != key:
        program = overlay.load_program(directory)
        state = None
        if program is not None:
            stale = overlay.ledger_stale_rows(program.ledger, Path(WORKSPACE_DIR))
            state = (program.ledger, overlay.coverage_certificate(program.ledger, stale), stale,
                     overlay.load_frnoun_reviews(directory))
        cached = _FRNOUN_PROGRAM_CACHE["state"] = (key, state)
    if cached[1] is None:
        return None
    ledger, certificate, stale, reviews = cached[1]

    def checker(sheet, row_id, sub_id, column, text):
        def check(payloads):
            references = [reference for payload in payloads
                          for reference in _frnoun_references(payload)]
            reason, sheets = overlay.frnoun_cell_gate(references, ledger, certificate, stale)
            if reason is None and not overlay.frnoun_text_reviewed(
                    reviews, sheet, row_id, sub_id, column, text):
                return "frnoun_unreviewed", []
            return reason, sheets
        return check

    return checker


def _describe_payload(payload_hex):
    """Describe one SeString payload for EN/FR overlay pairing.

    Returns ``(canonical, presentation_only, replacement, literal_texts,
    has_locale_lookup, locale_codes)``; ``locale_codes`` is the sorted tuple of
    distinct locale lookup codes (hex strings such as ``"0x33"``).
    """
    from server_tools.tag_context import OVERLAY_TECHNICAL_ARGS, describe

    try:
        raw_payload = bytes.fromhex(payload_hex)
    except (TypeError, ValueError):
        raw_payload = b""
    if (len(raw_payload) >= 2 and raw_payload[0] == 0x02
            and raw_payload[1] in _OPAQUE_PASSTHROUGH_CODES):
        return ("opaque", raw_payload.hex().upper()), False, "", (), False, ()

    description = describe(payload_hex)
    if description.get("status") != "structurally_decoded":
        # Keep the descriptor shape stable, then fail this cell closed
        # below instead of crashing while indexing target_entry[5].
        return ("opaque", payload_hex), False, "", (), False, ()
    tree = description.get("tree")

    def canonical(value):
        if isinstance(value, list):
            return [canonical(item) for item in value]
        if isinstance(value, dict):
            if "text" in value:
                return {"text": "<localized-text>"}
            return {key: canonical(item) for key, item in sorted(value.items())}
        return value

    codes = []
    literal_texts = []
    def collect(value, *, technical_sheet_name=False):
        if isinstance(value, dict):
            if "code" in value:
                codes.append(value["code"])
            if "text" in value:
                if value["text"] and not technical_sheet_name:
                    literal_texts.append(value["text"])
                return
            args = value.get("args")
            if isinstance(args, list):
                # Narrow table on purpose: any literal outside these
                # arguments is compared EN/FR (see tag_context).
                technical_args = OVERLAY_TECHNICAL_ARGS.get(value.get("code"), frozenset())
                for index, item in enumerate(args):
                    collect(item, technical_sheet_name=index in technical_args)
                return
            for item in value.values():
                collect(item, technical_sheet_name=technical_sheet_name)
        elif isinstance(value, list):
            for item in value:
                collect(item, technical_sheet_name=technical_sheet_name)
    collect(tree)
    presentation_only = bool(codes) and all(
        code in _PRESENTATION_ONLY_CODES
        for code in codes
    )
    # Preserve textual whitespace operations; styling and locale-specific
    # discretionary breaks may be omitted from translated prose.
    if codes and all(code == "0x1f" for code in codes):
        replacement = "2d"  # Hyphen -> literal '-'.
    elif codes and all(code == "0x1d" for code in codes):
        replacement = "c2a0"  # NonBreakingSpace -> UTF-8 U+00A0.
    elif codes and all(code == "0x10" for code in codes):
        replacement = payload_hex  # Keep the source's explicit line break.
    else:
        replacement = ""
    # Sheet (0x28) and SwitchPlatform (0x42) are lookups, not Italian
    # grammatical renderers. Keep their French-native payloads, but record
    # their sheet dependencies and require dependency closure at inject.
    # Noun processors remain blocked because EN/DE/FR inflection rules
    # cannot render Italian. LevelPos (0x61) reads a Level row and renders
    # a place name plus coordinates in the client locale: it is blocked
    # here exactly as in the bilingual review, and deliberately NOT
    # recorded as a Level dependency (that sheet is not an overlay target).
    locale_codes = tuple(sorted({code for code in codes if code in _LOCALE_LOOKUP_CODES},
                                key=lambda value: int(value, 16)))
    has_locale_lookup = bool(locale_codes)
    return (canonical(tree), presentation_only, replacement, tuple(literal_texts),
            has_locale_lookup, locale_codes)


def _localized_tag_pairs(source_text, target_raw, translation, tags):
    """Pair EN placeholder identities with the target locale's native payloads.

    Returns ``[(en_id, fr_id_or_None, payload_or_replacement_hex), ...]`` in
    the order the historic map was built. ``fr_id`` is the placeholder id of
    the paired payload in this cell's FR tag dictionary (as produced by
    ``parse_sestring`` on ``target_raw``); it is ``None`` for presentation-only
    EN tags, which are replaced by typography and have no FR counterpart.

    A translated string must retain the exact placeholder multiset. Pairing the
    source and target occurrences lets the overlay keep French SeString payloads
    (including locale-specific grammatical branches) while replacing prose.
    Every refusal raises ``OverlaySkip`` (a ValueError) with a typed reason.
    """
    source_ids = re.findall(r"\{(\d+)\}", source_text or "")
    translated_ids = re.findall(r"\{(\d+)\}", translation or "")
    if sorted(source_ids, key=lambda value: int(value)) != sorted(
            translated_ids, key=lambda value: int(value)):
        raise OverlaySkip("La traduzione non conserva esattamente i tag della cella sorgente.",
                          "placeholder_multiset_mismatch")
    target_tags, target_reverse, counter = {}, {}, [1]
    target_text = parse_sestring(target_raw, 0, target_tags, target_reverse, counter)
    target_ids = re.findall(r"\{(\d+)\}", target_text)
    opaque_passthrough_codes = _OPAQUE_PASSTHROUGH_CODES

    source_descriptors = [(tag_id, *_describe_payload(tags[tag_id])) for tag_id in source_ids]
    target_descriptors = [(tag_id, *_describe_payload(target_tags[tag_id])) for tag_id in target_ids]

    # These codes are undocumented by Dalamud. Carry them only when the full
    # framed payload matches byte-for-byte in both locales with equal counts;
    # this preserves the FR-native payload without guessing its meaning.
    def exact_opaque_payloads(entries, tag_map):
        grouped = {}
        for entry in entries:
            if entry[2] or isinstance(entry[1], dict):
                continue
            tag_id = entry[0]
            try:
                raw = bytes.fromhex(tag_map[tag_id])
            except (KeyError, TypeError, ValueError) as exc:
                raise OverlaySkip("Opaque SeString payload is invalid",
                                  "opaque_payload_invalid") from exc
            framed = _read_tag(raw, 0) if raw else None
            if (len(raw) < 4 or raw[0] != 0x02
                    or raw[1] not in opaque_passthrough_codes
                    or framed is None or framed[1] != len(raw) or framed[0] != raw):
                # A passthrough code with broken framing is an invalid opaque
                # payload; any other undecodable macro is unsupported here.
                reason = ("opaque_payload_invalid"
                          if len(raw) >= 2 and raw[0] == 0x02 and raw[1] in opaque_passthrough_codes
                          else "opaque_payload_unsupported")
                raise OverlaySkip("Il tag EN/FR non risolvibile non puo essere trasferito nell'overlay italiano.",
                                  reason)
            grouped.setdefault(raw.hex().upper(), []).append(tag_id)
        return grouped

    source_opaque = exact_opaque_payloads(source_descriptors, tags)
    target_opaque = exact_opaque_payloads(target_descriptors, target_tags)
    if source_opaque.keys() != target_opaque.keys() or any(
            len(source_opaque[key]) != len(target_opaque[key]) for key in source_opaque):
        raise OverlaySkip("I payload opachi EN/FR differiscono o il numero di occorrenze non coincide.",
                          "opaque_payload_mismatch")

    source_semantic = [entry for entry in source_descriptors
                       if not entry[2] and isinstance(entry[1], dict)]
    target_semantic = [entry for entry in target_descriptors
                       if not entry[2] and isinstance(entry[1], dict)]
    if any(not isinstance(entry[1], dict) for entry in source_semantic + target_semantic):
        raise OverlaySkip("Il tag EN/FR non risolvibile non può essere trasferito nell'overlay italiano.",
                          "unresolved_tag_structure")
    # Locale lookups (FrNoun, other noun processors, particles, ordinals,
    # LevelPos) in ANY FR payload of the cell block the overlay regardless of
    # the EN side. Checked before the semantic alignment: EN uses EnNoun where
    # FR uses FrNoun, so the alignment would otherwise fail first and hide the
    # real (deferred) reason behind ``semantic_tags_unalignable``. Every such
    # cell was already skipped; only the reported reason changes.
    target_locale_codes = {code for entry in target_descriptors if entry[5] for code in entry[6]}
    if target_locale_codes:
        reason, macros, dependency = _locale_lookup_skip_reason(target_locale_codes)
        raise OverlaySkip(
            "Il tag usa una lookup di testo dipendente dalla lingua non verificata per l'italiano.",
            reason, macros=macros, dependency=dependency,
        )
    # Locales may reorder placeholders along with the surrounding sentence.
    # Pair semantic payloads by their text-normalized structure, not by their
    # position in the raw strings. Repeated structures are only safe when the
    # payload bytes are identical within each language; otherwise occurrence
    # identity cannot be recovered after localization and we fail closed.
    source_groups = {}
    target_groups = {}
    for entry in source_semantic:
        key = json.dumps(entry[1], sort_keys=True, separators=(",", ":"))
        source_groups.setdefault(key, []).append(entry)
    for entry in target_semantic:
        key = json.dumps(entry[1], sort_keys=True, separators=(",", ":"))
        target_groups.setdefault(key, []).append(entry)
    if source_groups.keys() != target_groups.keys() or any(
            len(source_groups[key]) != len(target_groups[key]) for key in source_groups):
        raise OverlaySkip("I tag semantici EN/FR non sono allineabili; overlay interrotto per sicurezza.",
                          "semantic_tags_unalignable")

    paired_semantic = []
    for descriptor_key, source_group in source_groups.items():
        target_group = target_groups[descriptor_key]
        if len(source_group) > 1:
            source_payloads = {tags[entry[0]].upper() for entry in source_group}
            target_payloads = {target_tags[entry[0]].upper() for entry in target_group}
            if len(source_payloads) > 1 or len(target_payloads) > 1:
                raise OverlaySkip("Tag semantici duplicati EN/FR ambigui dopo il riordino.",
                                  "duplicate_semantic_ambiguous")
        paired_semantic.extend(zip(source_group, target_group))

    for source_entry, target_entry in paired_semantic:
        # Locale lookups in target payloads already raised above.
        if source_entry[4] != target_entry[4]:
            raise OverlaySkip(
                "Il tag contiene testo incorporato EN/FR diverso, non ancora revisionato in italiano.",
                "embedded_text_differs",
            )
        if target_entry[4]:
            raise OverlaySkip(
                "Il tag contiene testo incorporato FR non revisionato in italiano.",
                "embedded_text_unreviewed",
            )
    localized = {}
    pairs = []
    for payload_hex, source_group in source_opaque.items():
        # Duplicate groups contain byte-identical payloads, so pairing their
        # occurrences cannot substitute a different runtime argument.
        for source_id, target_id in zip(source_group, target_opaque[payload_hex]):
            localized[source_id] = target_tags[target_id].upper()
            pairs.append((source_id, target_id, localized[source_id]))
    # Bold, italic and non-breaking-space payloads affect presentation only.
    # If a locale omits or places these differently, the translated prose may
    # safely use its ordinary typography; all other macros must structurally
    # align before native target-locale payloads are reused.
    for source_id, _, presentation_only, replacement, _, _, _ in source_descriptors:
        if presentation_only:
            localized[source_id] = replacement
            pairs.append((source_id, None, replacement))
    for (source_id, *_), (target_id, *_) in paired_semantic:
        payload = target_tags[target_id]
        previous = localized.setdefault(source_id, payload)
        if previous != payload:
            raise OverlaySkip("Tag EN ambiguo verso payload FR diversi nella stessa cella.",
                              "ambiguous_target_payload")
        pairs.append((source_id, target_id, payload))
    return pairs


def _localized_tag_map(source_text, target_raw, translation, tags):
    """Map EN placeholder identities onto the target locale's native payloads.

    Thin wrapper over ``_localized_tag_pairs``: replaying the pairs in order
    rebuilds exactly the historic ``{en_id: payload_hex}`` dict (assignment
    order and last-writer semantics are those of the original builder; any
    conflicting semantic pair has already raised ``OverlaySkip``).
    """
    localized = {}
    for source_id, _, payload in _localized_tag_pairs(source_text, target_raw, translation, tags):
        localized[source_id] = payload
    return localized


def _sheet_lookup_dependency_records(tags):
    """Return structured sheet lookups embedded in localized SeString payloads.

    These are runtime dependencies, not evidence that the destination data is
    translated. The compiler records them so SQPACK preflight can require the
    referenced sheet in the same batch or verify that its exact compiled output
    is already live.

    A ``Sheet``/``SheetSub`` node found inside the row or column argument
    (``args[1]``/``args[2]``) of an enclosing ``Sheet`` only supplies an
    integer index: it is recorded with ``"nested": True``. Every other node
    may be rendered in the text, where the client can redirect the lookup to
    another (text) sheet (Dalamud SheetRedirectResolver); it carries no
    ``nested`` key, as in manifests compiled before this distinction.
    """
    from server_tools.tag_context import describe

    dependencies = {}

    def literal_sheet(expression):
        if not isinstance(expression, dict):
            return None
        parts = expression.get("string")
        if not isinstance(parts, list) or any(
                not isinstance(part, dict) or set(part) != {"text"}
                or not isinstance(part["text"], str) for part in parts):
            return None
        value = "".join(part["text"] for part in parts).casefold()
        if re.fullmatch(r"[a-z0-9_]+(?:/[a-z0-9_]+)*", value):
            return value
        return None

    def record(item, nested):
        if nested:
            item["nested"] = True
        dependencies[json.dumps(item, sort_keys=True)] = item

    def visit(node, nested=False):
        if isinstance(node, dict):
            code = node.get("code")
            args = node.get("args")
            if isinstance(args, list):
                if code == "0x42":  # SwitchPlatform always reads Platform.
                    row_id = (args[0].get("integer") if args
                              and isinstance(args[0], dict)
                              and type(args[0].get("integer")) is int else None)
                    item = {"sheet": "platform", "macro": "SwitchPlatform",
                            "row_id": row_id}
                    dependencies[json.dumps(item, sort_keys=True)] = item
                elif code == "0x28" and args:  # Sheet(sheet, row, column, ...)
                    target = literal_sheet(args[0])
                    if target:
                        row_id = (args[1].get("integer") if len(args) > 1
                                  and isinstance(args[1], dict)
                                  and type(args[1].get("integer")) is int else None)
                        column = (args[2].get("integer") if len(args) > 2
                                  and isinstance(args[2], dict)
                                  and type(args[2].get("integer")) is int else None)
                        record({"sheet": target, "macro": "Sheet",
                                "row_id": row_id, "column": column}, nested)
                elif code == "0x41":  # SheetSub can read either named sheet.
                    for index in (0, 4):
                        if index < len(args):
                            target = literal_sheet(args[index])
                            if target:
                                record({"sheet": target, "macro": "SheetSub",
                                        "row_id": None, "column": None}, nested)
                elif code == "0x33" and args:
                    # FrNoun renders Attributive + the noun row; compiled only
                    # behind _frnoun_checker. Every sheet its name can redirect
                    # to is recorded, a superset of the rows it can reach.
                    from italian_attributive_overlay import FRNOUN_REDIRECT_TARGETS
                    target = literal_sheet(args[0])
                    if target:
                        for sheet in ("attributive",) + FRNOUN_REDIRECT_TARGETS.get(target, (target,)):
                            record({"sheet": sheet, "macro": "FrNoun",
                                    "row_id": None, "column": None}, nested)
                if code == "0x28":
                    # Row/column arguments are integer indices: anything in
                    # them is nested; the sheet name and extra arguments keep
                    # the enclosing context.
                    for index, value in enumerate(args):
                        visit(value, nested or index in (1, 2))
                    for key, value in node.items():
                        if key != "args":
                            visit(value, nested)
                    return
            for value in node.values():
                visit(value, nested)
        elif isinstance(node, list):
            for value in node:
                visit(value, nested)

    for payload_hex in set(tags.values()):
        if not isinstance(payload_hex, str):
            continue
        context = describe(payload_hex)
        if context.get("status") == "structurally_decoded":
            visit(context.get("tree"))
    return [dependencies[key] for key in sorted(dependencies)]


def _sheet_lookup_dependencies(tags):
    """Return distinct literal target sheets from lookup payloads."""
    return sorted({item["sheet"] for item in _sheet_lookup_dependency_records(tags)})


def _legacy_tag_aliases(name, schema, csv_rows, meta_rows):
    """Match placeholder numbers from older CSV exports to current tag bytes.

    Older exporters could assign different numbers to the same SeString tag.
    The bytes are the real identity, so align the old CSV with the untouched
    EXD source and use the current raw tag bytes when compiling.
    """
    source_tags, reverse, counter = {}, {}, [1]
    source_values = {}
    for _, _, file_name, exd in _page_files(name, schema):
        for record in _row_records(exd, schema):
            for sub in record["subs"]:
                key = (record["row_id"], sub["sub_id"])
                values = {}
                for col_index, (typ, _) in enumerate(schema["columns"]):
                    if typ == 0:
                        values[col_index] = _string_value(
                            exd, record, sub["fixed"], schema["columns"],
                            col_index, source_tags, reverse, counter)
                source_values[key] = values

    aliases = {}
    conflicts = set()
    first = 2 if schema["variant"] == 2 else 1
    for row, meta in zip(csv_rows, meta_rows):
        source = source_values.get((int(meta["row_id"]), meta["sub_id"]), {})
        for col_index, (typ, _) in enumerate(schema["columns"]):
            if typ != 0 or first + col_index >= len(row):
                continue
            old_tokens = re.findall(r"\{(\d+)\}", row[first + col_index])
            current_tokens = re.findall(r"\{(\d+)\}", source.get(col_index, ""))
            if len(old_tokens) != len(current_tokens):
                continue
            for old_id, current_id in zip(old_tokens, current_tokens):
                raw = source_tags.get(current_id)
                if raw is None:
                    continue
                if old_id in aliases and aliases[old_id] != raw:
                    conflicts.add(old_id)
                else:
                    aliases[old_id] = raw
    for key in conflicts:
        aliases.pop(key, None)
    return aliases


# FR-anchored bundles (FR_ANCHOR_FLIP_SPEC.md section 2): _original.csv is the
# verified French baseline, _tags.json its FR dictionary, the CSV is Italian
# with FR placeholder ids. The marker lives only in _meta.json.
FR_ANCHOR_TARGET_ERROR = "Bundle ancorato al francese: compilare solo verso lo slot fr"
FR_ANCHOR_BILINGUAL_ERROR = "workspace ancorato al francese: revisione bilingue non applicabile"
# Only an explicit NewLine may extend the FR dictionary (spec section 3.3).
FR_ANCHOR_EXTENDED_TAG_CODES = frozenset({0x10})
# Spec 3.3: only the argument-less NewLine may be added as an extended id.
FR_ANCHOR_EXTENDED_TAG_PAYLOADS = frozenset({"02100103"})


def _bundle_anchor_language(meta):
    """Anchor language of a bundle from its parsed _meta.json.

    ``"fr"`` only for ``csv_source_language == "fr"`` with ``source_language``
    ``"fr"`` or absent; ``"en"`` when the marker is missing (every existing
    bundle). Any other marker raises a named ValueError.
    """
    if meta is None:
        return "en"
    if not isinstance(meta, dict):
        raise ValueError("Marcatore di ancoraggio incoerente: _meta.json non è un oggetto.")
    if "csv_source_language" not in meta:
        return "en"
    marker = meta.get("csv_source_language")
    source = meta.get("source_language")
    if marker == "fr" and source in (None, "fr"):
        return "fr"
    raise ValueError(
        "Marcatore di ancoraggio incoerente: csv_source_language="
        f"{marker!r}, source_language={source!r} (ammesso solo fr con source_language fr o assente)."
    )


def bundle_anchor_language(name):
    """Anchor language of the workspace bundle ``name`` (missing meta: en)."""
    path = os.path.join(WORKSPACE_DIR, f"{name}_meta.json")
    try:
        with open(path, "rb") as stream:
            raw = stream.read()
    except FileNotFoundError:
        return "en"
    return _bundle_anchor_language(json.loads(raw.decode("utf-8")))


def _verified_baseline_artifact(baseline_root, entries, relative):
    """Bytes of one baseline artifact, checked against the baseline manifest."""
    item = entries.get(relative)
    if not isinstance(item, dict):
        raise ValueError(f"File mancante nel manifest baseline: {relative}")
    path = Path(baseline_root) / relative
    resolved = path.resolve()
    if path.is_symlink() or not resolved.is_relative_to(Path(baseline_root).resolve()):
        raise ValueError(f"Percorso baseline non sicuro: {relative}")
    raw = path.read_bytes()
    if len(raw) != item["bytes"] or hashlib.sha256(raw).hexdigest() != item["sha256"]:
        raise ValueError(f"Checksum baseline non valido: {relative}")
    return raw


def _verify_fr_anchor_tags(name, tags, meta):
    """The FR-anchored dictionary is the verified FR baseline dictionary.

    Every baseline id must carry the exact baseline payload; an extra id is
    accepted only if listed in ``meta["conversion"]["tags_extended"]``,
    structurally decodable and an explicit NewLine. No legacy aliasing.
    """
    from server_tools.tag_context import describe
    from server_tools.translation_schema import payload_code

    baseline_root, entries, _ = _current_source_baseline()
    relative = f"fr/{name}_original_fr_tags.json"
    try:
        baseline_tags = json.loads(_verified_baseline_artifact(
            baseline_root, entries, relative).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Dizionario tag FR del baseline non leggibile: {relative}") from exc
    if not isinstance(tags, dict) or not isinstance(baseline_tags, dict):
        raise ValueError(f"Dizionario tag FR non valido: {name}")
    for tag_id, payload in baseline_tags.items():
        if tags.get(tag_id) != payload:
            raise ValueError(
                f"Dizionario tag diverso dal francese del baseline verificato: {name}, tag {{{tag_id}}}."
            )
    conversion = meta.get("conversion") if isinstance(meta, dict) else None
    extended = conversion.get("tags_extended", []) if isinstance(conversion, dict) else []
    if (not isinstance(extended, list)
            or any(not isinstance(item, str) or not re.fullmatch(r"[0-9]+", item)
                   for item in extended)):
        raise ValueError(f"conversion.tags_extended non valido: {name}")
    if set(extended) & set(baseline_tags):
        raise ValueError(f"conversion.tags_extended ridefinisce un tag del baseline FR: {name}")
    for tag_id in sorted(set(tags) - set(baseline_tags), key=lambda value: (len(value), value)):
        payload = tags[tag_id]
        if tag_id not in extended:
            raise ValueError(
                f"Tag {{{tag_id}}} assente dal baseline FR e non elencato in conversion.tags_extended: {name}."
            )
        if (not isinstance(payload, str)
                or describe(payload).get("status") != "structurally_decoded"
                or payload_code(payload) not in FR_ANCHOR_EXTENDED_TAG_CODES
                or payload.upper() not in FR_ANCHOR_EXTENDED_TAG_PAYLOADS):
            raise ValueError(f"Tag esteso {{{tag_id}}} non decodificabile o non ammesso: {name}.")
    missing = sorted(set(extended) - set(tags), key=lambda value: (len(value), value))
    if missing:
        raise ValueError(f"conversion.tags_extended elenca tag assenti dal dizionario: "
                         f"{', '.join(missing)} ({name}).")
    return baseline_tags


def _fr_anchored_cell_guard(source_text, translation, tags, *, embedded_reviewed=False,
                            frnoun=None):
    """Refuse one FR-anchored Italian cell with a typed ``OverlaySkip``.

    Order: placeholder policy fr-anchored-v1, locale lookups of the payloads
    the Italian references (codes and dependencies of ``_localized_tag_pairs``),
    undecoded non-opaque payloads, French text leaves inside payloads (unless
    a validated review covers them: ``embedded_reviewed``). Returns the
    {tag_id: payload} dictionary used by the Italian text.

    ``frnoun`` is the gate of ``_frnoun_checker``: with it, a cell whose only
    locale lookup is FrNoun passes when every referenced noun row (or, for a
    dynamic RowID, every reachable sheet) has Italian selectors.
    """
    from server_tools.translation_schema import POLICY_FR_ANCHORED_V1, validate_placeholders
    from tag_review.tag_nested_overlay import candidate_leaves

    try:
        validate_placeholders(source_text, translation, tags, policy=POLICY_FR_ANCHORED_V1)
    except ValueError as exc:
        raise OverlaySkip(
            f"La traduzione viola la policy placeholder {POLICY_FR_ANCHORED_V1} "
            f"rispetto al sorgente francese: {exc}",
            "placeholder_policy_violation") from exc
    used = {tag_id: tags[tag_id] for tag_id in dict.fromkeys(re.findall(r"\{(\d+)\}", translation))}
    descriptors = {tag_id: _describe_payload(payload) for tag_id, payload in used.items()}
    locale_codes = {code for entry in descriptors.values() if entry[4] for code in entry[5]}
    if locale_codes:
        reason, macros, dependency = _locale_lookup_skip_reason(locale_codes)
        if locale_codes == {"0x33"} and frnoun is not None:
            reason, _ = frnoun([used[tag_id] for tag_id, entry in descriptors.items()
                                if entry[4]])
        if reason:
            raise OverlaySkip(
                "Il tag usa una lookup di testo dipendente dalla lingua non verificata per l'italiano.",
                reason, macros=macros, dependency=dependency,
            )
    for tag_id, entry in descriptors.items():
        if isinstance(entry[0], tuple) and entry[0] and entry[0][0] == "opaque":
            try:
                raw = bytes.fromhex(used[tag_id])
            except (TypeError, ValueError):
                raw = b""
            if len(raw) >= 2 and raw[0] == 0x02 and raw[1] in _OPAQUE_PASSTHROUGH_CODES:
                framed = _read_tag(raw, 0)
                if len(raw) < 4 or framed is None or framed[1] != len(raw) or framed[0] != raw:
                    raise OverlaySkip("Opaque SeString payload is invalid", "opaque_payload_invalid")
                continue  # Byte-identical FR payload carried as is.
            raise OverlaySkip("Il tag francese non è decodificabile: overlay italiano non sicuro.",
                              "opaque_payload_unsupported")
    if not embedded_reviewed:
        for tag_id in descriptors:
            try:
                leaves = candidate_leaves(bytes.fromhex(used[tag_id]))
            except (TypeError, ValueError) as exc:
                raise OverlaySkip("Struttura del tag francese non risolvibile.",
                                  "unresolved_tag_structure") from exc
            # Empty If/Switch branches carry no text: like _describe_payload in
            # the EN-anchored branch, only non-empty leaves need a review.
            if any(not str(path).endswith("/empty") for path in leaves):
                raise OverlaySkip(
                    "Il tag contiene testo incorporato FR non revisionato in italiano.",
                    "embedded_text_unreviewed",
                )
    return used


def _encode_value(fixed, columns, index, value):
    typ, offset = columns[index]
    if value is None or value == "":
        return
    if typ == 0x00:
        return
    if typ == 0x01:
        fixed[offset] = 1 if str(value).lower() in ("1", "true", "yes") else 0
        return
    if 0x19 <= typ <= 0x20:
        mask = 1 << (typ - 0x19)
        if str(value).lower() in ("1", "true", "yes"):
            fixed[offset] |= mask
        else:
            fixed[offset] &= ~mask
        return
    if str(value).startswith("@HEX:"):
        raw = bytes.fromhex(str(value)[5:])
        width = _field_width(columns, index, len(fixed))
        if len(raw) > width:
            # A longer blob would spill into the next field (possibly a string
            # pointer) instead of staying inside its own column.
            raise ValueError(f"Valore @HEX della colonna {index} più lungo del campo "
                             f"({len(raw)} > {width} byte)")
        fixed[offset:offset + len(raw)] = raw; return
    formats = {0x02: ">b", 0x03: ">B", 0x04: ">h", 0x05: ">H", 0x06: ">i", 0x07: ">I", 0x09: ">f"}
    if typ in formats:
        struct.pack_into(formats[typ], fixed, offset, float(value) if typ == 0x09 else int(value))


def _string_pool_order(columns):
    """String columns in the order retail EXD pools store them.

    Ascending physical offset of the field in the EXH (column index only
    breaks ties, which distinct string pointers never have). Verified against
    every live FR/EN page of the 2026.09.15 baseline.
    """
    return sorted((index for index, (typ, _) in enumerate(columns) if typ == 0),
                  key=lambda index: (columns[index][1], index))


class CompileSchemaError(ValueError):
    """EXH layout the page compiler cannot rewrite without losing data."""


class CompiledPageStructureError(ValueError):
    """A compiled EXD page is not a structurally faithful copy of its source."""


def _non_string_span(columns, index, row_size):
    """Byte span [start, end) really written by a non-string column."""
    typ, offset = columns[index]
    if typ == 0x01 or 0x19 <= typ <= 0x20:
        # Bool and packed bit flags touch exactly one byte; several bit flags
        # legitimately share it.
        return offset, offset + 1
    return offset, offset + _field_width(columns, index, row_size)


def _validate_compile_schema(schema):
    """Reject EXH layouts whose string pointers could be lost or overwritten.

    P1: two string columns at the same (or overlapping) offset would let the
    second pointer silently replace the first. P2: non-string fields are
    encoded after the pointers, so a field overlapping a pointer would restore
    stale bytes into it. Non-string fields may overlap each other (packed bit
    flags share a byte), never a string pointer.
    """
    columns, row_size = schema["columns"], schema["row_size"]
    pointers = sorted((offset, index) for index, (typ, offset) in enumerate(columns) if typ == 0)
    for offset, index in pointers:
        if offset + 4 > row_size:
            raise CompileSchemaError(
                f"Schema non compilabile: puntatore stringa della colonna {index} "
                f"(offset {offset}) oltre la riga di {row_size} byte")
    for (first_offset, first), (second_offset, second) in zip(pointers, pointers[1:]):
        if second_offset < first_offset + 4:
            raise CompileSchemaError(
                f"Schema non compilabile: colonne stringa {first} e {second} con offset "
                f"sovrapposti ({first_offset}, {second_offset}); una traduzione andrebbe persa")
    for index, (typ, _) in enumerate(columns):
        if typ == 0:
            continue
        start, end = _non_string_span(columns, index, row_size)
        for offset, string_index in pointers:
            if start < offset + 4 and offset < end:
                raise CompileSchemaError(
                    f"Schema non compilabile: colonna {index} (tipo 0x{typ:02X}, byte "
                    f"{start}-{end - 1}) sovrapposta al puntatore stringa della colonna "
                    f"{string_index} (byte {offset}-{offset + 3})")


def _verify_compiled_page_structure(original, compiled, schema, fixed_columns=None):
    """Fail-closed structural check of a compiled page against its live source.

    Pure function, independent from the compiler's own bookkeeping: the
    compiled page must keep the source rows/subrows (ids and counts), every
    non-string fixed byte and the page payload residue; header sizes must add
    up to the file length, rows must be contiguous with no trailing bytes, and
    each row pool must be exactly the NUL-terminated strings referenced by its
    pointers, contiguous and non-overlapping, followed by at most 3 zero bytes.
    ``fixed_columns`` maps ``(row_id, sub_id)`` to the non-string columns that
    row may change (Italian FrNoun selectors); every other fixed byte stays.
    Raises CompiledPageStructureError naming the first violation.
    """
    def fail(detail):
        raise CompiledPageStructureError(f"Struttura EXD compilata non valida: {detail}")

    try:
        source_records = _row_records(original, schema)
    except (ValueError, struct.error) as exc:
        fail(f"pagina sorgente illeggibile ({exc})")
    raw = compiled
    if len(raw) < 32 or raw[:4] != b"EXDF":
        fail("magic EXDF assente")
    if struct.unpack(">H", raw[4:6])[0] != 2:
        fail("versione EXDF diversa da 2")
    if any(raw[16:32]):
        fail("byte riservati dell'header non nulli")
    index_size, data_size = struct.unpack(">II", raw[8:16])
    if 32 + index_size + data_size != len(raw):
        fail(f"header 32+{index_size}+{data_size} diverso dalla lunghezza {len(raw)}")
    if index_size % 8:
        fail("dimensione indice non multipla di 8")
    if index_size // 8 != len(source_records):
        fail(f"{index_size // 8} righe invece di {len(source_records)}")
    columns, row_size, variant = schema["columns"], schema["row_size"], schema["variant"]
    pointers = [(index, offset) for index, (typ, offset) in enumerate(columns) if typ == 0]
    pointer_offsets = [offset for _, offset in pointers]
    residue = _page_payload_residue(source_records)
    step = row_size + (2 if variant == 2 else 0)
    expected_offset = 32 + index_size
    unpack_pointer = struct.Struct(">I").unpack_from
    for position, source in enumerate(source_records):
        row_id, row_offset = struct.unpack_from(">II", raw, 32 + 8 * position)
        if row_id != source["row_id"]:
            fail(f"riga {row_id} al posto della riga {source['row_id']} (posizione {position})")
        if row_offset != expected_offset:
            fail(f"riga {row_id}: offset {row_offset} non contiguo ({expected_offset})")
        if row_offset + 6 > len(raw):
            fail(f"riga {row_id}: header oltre la fine del file")
        payload_size, sub_count = struct.unpack_from(">IH", raw, row_offset)
        if sub_count != source["sub_count"]:
            fail(f"riga {row_id}: {sub_count} subrow invece di {source['sub_count']}")
        body_start = row_offset + 6
        body_end = body_start + payload_size
        if body_end > len(raw):
            fail(f"riga {row_id}: payload oltre la fine del file")
        if payload_size % 4 != residue:
            fail(f"riga {row_id}: residuo payload {payload_size % 4} diverso dal live {residue}")
        pool_start = body_start + sub_count * step
        if pool_start > body_end:
            fail(f"riga {row_id}: fixed data oltre il payload")
        pool_size = body_end - pool_start
        spans = set()
        for sub_index, source_sub in enumerate(source["subs"]):
            cursor = body_start + sub_index * step
            if variant == 2:
                sub_id = struct.unpack_from(">H", raw, cursor)[0]
                cursor += 2
                if sub_id != source_sub["sub_id"]:
                    fail(f"riga {row_id}: subrow {sub_id} al posto di {source_sub['sub_id']}")
            fixed = raw[cursor:cursor + row_size]
            reference = source_sub["fixed"]
            skipped = [(offset, offset + 4) for offset in pointer_offsets]
            for index in (fixed_columns or {}).get((row_id, source_sub["sub_id"]), ()):
                if columns[index][0] == 0 or 0x19 <= columns[index][0] <= 0x20:
                    fail(f"riga {row_id}: colonna {index} non ammessa come selettore")
                skipped.append((columns[index][1],
                                columns[index][1] + _field_width(columns, index, row_size)))
            previous = 0
            for start, end in sorted(skipped):
                if fixed[previous:start] != reference[previous:start]:
                    fail(f"riga {row_id}/{source_sub['sub_id']}: byte fissi non-stringa alterati")
                previous = max(previous, end)
            if fixed[previous:] != reference[previous:]:
                fail(f"riga {row_id}/{source_sub['sub_id']}: byte fissi non-stringa alterati")
            for index, offset in pointers:
                relative = unpack_pointer(fixed, offset)[0]
                if relative >= pool_size:
                    fail(f"riga {row_id}/{source_sub['sub_id']} colonna {index}: puntatore "
                         f"{relative} fuori dal pool di {pool_size} byte")
                end = raw.find(b"\x00", pool_start + relative, body_end)
                if end < 0:
                    fail(f"riga {row_id}/{source_sub['sub_id']} colonna {index}: stringa non terminata")
                spans.add((relative, end + 1 - pool_start))
        cursor = 0
        for start, end in sorted(spans):
            if start != cursor:
                fail(f"riga {row_id}: buco o sovrapposizione nel pool all'offset {start} "
                     f"(atteso {cursor})")
            cursor = end
        padding = raw[pool_start + cursor:body_end]
        if len(padding) > 3 or any(padding):
            fail(f"riga {row_id}: padding del pool non valido ({len(padding)} byte)")
        expected_offset = body_end
    if expected_offset != len(raw):
        fail(f"{len(raw) - expected_offset} byte di coda dopo l'ultima riga")


def _page_payload_residue(records):
    """Return the row payload size modulo 4 used by the original page.

    Most retail pages pad each row so that payload + 2 (the subrow count
    field) is a multiple of 4 (residue 2); a few (Attributive, the GcRank*Text
    sheets, QuestDefineClient, ...) pad the payload itself to 4 (residue 0).
    The rule is not recorded in the EXH, so it is taken from the page: 0 only
    when every row of the original page uses it, otherwise the historic 2.
    """
    if records and all(record["payload_size"] % 4 == 0 for record in records):
        return 0
    return 2


def _compile_page(exd, schema, csv_values, tags, *, rendered_strings=None,
                  allow_empty_sentinel_overrides=False):
    if type(allow_empty_sentinel_overrides) is not bool:
        raise ValueError('Flag per le sentinelle vuote non booleano')
    overrides = dict(rendered_strings or {})
    consumed = set()
    for cell, raw in overrides.items():
        if not isinstance(raw, bytes) or not raw.endswith(b'\x00') or b'\x00' in raw[:-1]:
            raise ValueError('Stringa overlay non terminata correttamente')
    _validate_compile_schema(schema)
    records = _row_records(exd, schema)
    columns = schema["columns"]
    string_order = _string_pool_order(columns)
    payload_residue = _page_payload_residue(records)
    data_rows, index = bytearray(), []
    for record in records:
        rendered_subs, pool = [], bytearray()
        for sub in record["subs"]:
            key = (record["row_id"], sub["sub_id"])
            values = csv_values.get(key, {})
            fixed = bytearray(sub["fixed"])
            # Retail pools hold the strings of a row subrow by subrow and,
            # inside each subrow, in ascending physical offset of the string
            # field in the EXH, not in logical column order (Story's column 0,
            # Quest's column 1 and CustomTalk's column 2 sit after the other
            # string fields). Original pointers are read from the untouched
            # fixed data.
            for col_index in string_order:
                offset = columns[col_index][1]
                text = values.get(col_index)
                original_string = _raw_string(exd, record, sub["fixed"], columns, col_index)
                overlay_key = key + (col_index,)
                if overlay_key in overrides:
                    if text is None or original_string == b'\x00':
                        raise ValueError('Overlay su cella assente o sentinella vuota')
                    consumed.add(overlay_key)
                # Empty strings in the shipped EXD are meaningful
                # sentinels for optional fields (notably Item row 0 and
                # a few sparse item records). Never turn such a field
                # into a populated string during translation: the client
                # expects the original empty state and may dereference
                # the record differently when it is filled.
                rel = len(pool)
                if text is None or (text and original_string == b"\x00"
                                    and not allow_empty_sentinel_overrides):
                    pool.extend(original_string)
                else:
                    pool.extend(overrides[overlay_key] if overlay_key in overrides else compile_sestring(text, tags))
                struct.pack_into(">I", fixed, offset, rel)
            for col_index, (typ, _) in enumerate(columns):
                if typ != 0 and col_index in values:
                    _encode_value(fixed, columns, col_index, values[col_index])
            rendered_subs.append((sub["sub_id"], fixed))
        fixed_region = bytearray()
        for sub_id, fixed in rendered_subs:
            if schema["variant"] == 2:
                fixed_region.extend(struct.pack(">H", sub_id))
            fixed_region.extend(fixed)
        pad = (payload_residue - len(fixed_region) - len(pool)) % 4
        payload = fixed_region + pool + bytes(pad)
        row_offset = 32 + 8 * len(records) + len(data_rows)
        index.append((record["row_id"], row_offset))
        data_rows.extend(struct.pack(">IH", len(payload), record["sub_count"]))
        data_rows.extend(payload)
    if consumed != set(overrides):
        raise ValueError('Overlay riferito a cella non presente nella pagina')
    out = bytearray(b"EXDF\x00\x02\x00\x00")
    out.extend(struct.pack(">II", len(index) * 8, len(data_rows)))
    out.extend(bytes(16))
    for row_id, offset in index: out.extend(struct.pack(">II", row_id, offset))
    out.extend(data_rows)
    return bytes(out)


def _looks_machine_identifier(value):
    """Recognise common script/resource identifiers, not ordinary prose."""
    value = value.strip()
    if not value or any(char.isspace() for char in value):
        return False
    patterns = (
        r"[A-Za-z][A-Za-z0-9]*(?:_[A-Za-z0-9]+)+",
        r"[A-Z][A-Z0-9]*\d[A-Z0-9]*",
        r"(?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_./-]+",
        r"[a-z]+(?:[A-Z][A-Za-z0-9]*)+",
    )
    return any(re.fullmatch(pattern, value) for pattern in patterns)


def _records_by_key(exd, schema):
    return {
        (record["row_id"], sub["sub_id"]): (record, sub)
        for record in _row_records(exd, schema)
        for sub in record["subs"]
    }


def _is_technical_column_stats(item):
    total, same = item["total"], item["same"]
    if not total or not same or same / total < 0.95:
        return False
    identifier_ratio = item["identifiers"] / same
    return identifier_ratio >= 0.5


def _detect_technical_string_columns(name, schema):
    """Infer non-translatable columns from Square Enix's own localisations.

    Script keys and resource paths remain byte-identical in Japanese, German
    and French, while player-facing text changes. Comparing those untouched
    languages makes the protection patch-aware and avoids a sheet allow-list.
    """
    cached = _TECHNICAL_COLUMN_CACHE.get(name)
    if cached is not None:
        return cached
    string_columns = [i for i, (typ, _) in enumerate(schema["columns"]) if typ == 0]
    stats = {
        i: {"total": 0, "same": 0, "identifiers": 0, "unique": set()}
        for i in string_columns
    }
    canonical = {}
    for start_id, _ in schema["pages"]:
        language_pages = {}
        for language in ("ja", "de", "fr"):
            data = read_file(f"{name}_{start_id}_{language}.exd")
            if data:
                language_pages[language] = (data, _records_by_key(data, schema))
        if len(language_pages) < 2:
            continue
        common_keys = set.intersection(*(set(rows) for _, rows in language_pages.values()))
        for key in common_keys:
            for col_index in string_columns:
                raw_values = []
                for data, rows in language_pages.values():
                    record, sub = rows[key]
                    raw_values.append(_raw_string(
                        data, record, sub["fixed"], schema["columns"], col_index
                    )[:-1])
                if all(value in (b"", b"0") for value in raw_values):
                    continue
                item = stats[col_index]
                item["total"] += 1
                if not all(value == raw_values[0] for value in raw_values[1:]):
                    continue
                item["same"] += 1
                raw = raw_values[0]
                item["unique"].add(raw)
                try:
                    text = raw.decode("utf-8")
                except UnicodeDecodeError:
                    continue
                if _looks_machine_identifier(text):
                    item["identifiers"] += 1
                if b"\x02" not in raw:
                    canonical[(key[0], key[1], col_index)] = text
    protected = set(FORCED_TECHNICAL_STRING_COLUMNS.get(name, ()))
    for col_index, item in stats.items():
        if _is_technical_column_stats(item):
            protected.add(col_index)
    result = (frozenset(protected), {
        key: value for key, value in canonical.items() if key[2] in protected
    })
    _TECHNICAL_COLUMN_CACHE[name] = result
    return result


def enforce_forced_technical_strings(exh_name, file_name, raw):
    """Restore mandatory runtime identifiers inside a compiled EXD page.

    Canonical values come from Square Enix's untranslated JA/DE/FR pages, so
    this also repairs a downloaded release compiled from a contaminated EN
    page without touching any player-facing Italian text.
    """
    name = exh_name.lower().replace(".exh", "")
    forced = FORCED_TECHNICAL_STRING_COLUMNS.get(name, frozenset())
    if not forced:
        return raw
    exh = read_file(f"{name}.exh")
    if not exh:
        raise ValueError(f"Schema EXH non disponibile per la protezione tecnica di {name}.")
    schema = parse_exh(exh)
    invalid = sorted(i for i in forced if i >= len(schema["columns"]) or schema["columns"][i][0] != 0)
    if invalid:
        raise ValueError(f"Colonne tecniche non compatibili con lo schema {name}: {invalid}.")
    _, canonical = _detect_technical_string_columns(name, schema)
    values = {}
    for record in _row_records(raw, schema):
        for sub in record["subs"]:
            key = (record["row_id"], sub["sub_id"])
            replacements = {}
            for col_index in forced:
                canonical_value = canonical.get((record["row_id"], sub["sub_id"], col_index))
                if canonical_value is None:
                    raise ValueError(
                        f"Valore tecnico canonico assente: {name}, riga {record['row_id']}, "
                        f"colonna {col_index}."
                    )
                replacements[col_index] = canonical_value
            values[key] = replacements
    return _compile_page(raw, schema, values, {})


def compilation_inputs(name):
    inputs = {}
    for suffix in ('.csv', '_tags.json', '_meta.json', '_original.csv'):
        path = os.path.join(WORKSPACE_DIR, name + suffix)
        try:
            with open(path, 'rb') as stream:
                inputs[suffix] = stream.read()
        except FileNotFoundError:
            inputs[suffix] = None
    return inputs


def compilation_input_hashes(inputs):
    return {suffix: hashlib.sha256(data).hexdigest() if data is not None else None
            for suffix, data in inputs.items()}


def verify_compilation_inputs(name, manifest):
    expected = manifest.get('input_sha256')
    if not isinstance(expected, dict) or expected != compilation_input_hashes(compilation_inputs(name)):
        raise ValueError(f'Input cambiati o compilazione precedente senza impronte: {name}.csv. Ricompilare prima di pubblicare.')
    review = manifest.get('tag_review')
    if review is not None:
        if (not isinstance(review, dict) or type(review.get('schema_version')) is not int
                or review['schema_version'] != 1 or not isinstance(review.get('review_ids'), list)
                or not review['review_ids']):
            raise ValueError('Provenienza delle revisioni tag non valida.')
        store = review.get('store', '.tag-reviews')
        if store not in {'.tag-reviews', '.fr-tag-reviews'}:
            raise ValueError('Archivio revisioni non valido.')
        folder = Path(WORKSPACE_DIR)/store
        if folder.is_symlink():
            raise ValueError('La cartella delle revisioni tag non può essere un collegamento.')
        for identifier in review['review_ids']:
            if not isinstance(identifier, str) or not re.fullmatch(r'[0-9a-f]{64}', identifier):
                raise ValueError('Identificatore revisione tag non valido.')
            path = folder/(identifier+'.json')
            if path.is_symlink() or not path.is_file() or path.stat().st_size > 16*1024*1024:
                raise ValueError('Revisione tag mancante o non valida. Ricompilare.')
            if hashlib.sha256(path.read_bytes()).hexdigest() != identifier:
                raise ValueError('Revisione tag modificata dopo la compilazione. Ricompilare.')


def _align_metadata_by_identity(csv_rows, meta_rows, has_sub):
    """Join by stable game IDs, never by CSV row position."""
    indexed = {}
    for meta in meta_rows:
        key = (int(meta['row_id']), int(meta['sub_id']) if has_sub else None)
        if key in indexed:
            raise ValueError('Identità duplicata nei metadati EXD')
        indexed[key] = meta
    ordered, seen = [], set()
    for row in csv_rows:
        key = (int(row[0]), int(row[1]) if has_sub else None)
        if key in seen:
            raise ValueError('Identità duplicata nel CSV')
        if key not in indexed:
            raise ValueError('Identità CSV assente nei metadati EXD')
        seen.add(key)
        ordered.append(indexed[key])
    if seen != set(indexed):
        raise ValueError('Identità EXD mancanti nel CSV')
    return ordered


def _verify_identical_cells(output, schema, candidates):
    """Identities whose compiled string is byte-identical to the FR source.

    ``candidates`` maps ``(row, subrow, column)`` to the French source bytes
    of a non-technical, non-empty cell with IT = EN = FR. Only cells whose
    rendered output still carries exactly those bytes are returned: this is
    the proof recorded as ``verified_identical_cells`` for lookup closure.
    """
    if not candidates:
        return set()
    verified = set()
    for record in _row_records(output, schema):
        for sub in record["subs"]:
            for col_index, (typ, _) in enumerate(schema["columns"]):
                key = (record["row_id"], sub["sub_id"], col_index)
                if typ != 0 or key not in candidates:
                    continue
                if _raw_string(output, record, sub["fixed"], schema["columns"],
                               col_index) == candidates[key]:
                    verified.add(key)
    return verified


def _verify_italian_attributive_output(output, schema, values_by_identity, fixed_columns):
    """The compiled page holds exactly the Italian selectors that were planned."""
    columns = schema["columns"]
    for record in _row_records(output, schema):
        for sub in record["subs"]:
            identity = (record["row_id"], sub["sub_id"])
            for index in fixed_columns.get(identity, ()):
                if _decode_value(sub["fixed"], columns, index) != str(values_by_identity[identity][index]):
                    raise ValueError(f"Selettore italiano non scritto: riga {identity}, colonna {index}")


def _italian_attributive_overlay(name, schema, page_sources, values_by_file, rendered_by_file,
                                 csv_rows, first, has_sub):
    """Italian FrNoun data (FR_NOUN_ITALIAN_ATTRIBUTIVE_PLAN.md, F4) for one sheet.

    Off unless ``runtime/noun-classes/italian_attributive.json`` turns it on.
    Noun sheets get the ledger selectors as fixed-data values; Attributive
    gets the Italian groups 1-5. Returns ``(manifest_block, fixed_columns,
    allow_empty_sentinels)``, or ``(None, {}, False)`` when nothing applies.
    """
    import italian_attributive_overlay as overlay

    dalamud = overlay.NOUN_SHEET_NAMES.get(name)
    if dalamud is None and name != "attributive":
        return None, {}, False
    program = overlay.load_program(Path(WORKSPACE_DIR).parent / "noun-classes")
    if program is None:
        return None, {}, False
    columns = schema["columns"]
    block = dict(program.provenance)
    if name == "attributive":
        fr_rows, identities = {}, {}
        for _, _, file_name, original in page_sources:
            for record in _row_records(original, schema):
                if len(record["subs"]) != 1:
                    raise ValueError("Attributive: righe con subrow non previste")
                sub = record["subs"][0]
                fr_rows[record["row_id"]] = {
                    f"Col_{index}": _raw_string(original, record, sub["fixed"], columns,
                                                index)[:-1].decode("utf-8")
                    for index, (typ, _) in enumerate(columns) if typ == 0}
                identities[record["row_id"]] = (file_name, sub["sub_id"])
        changed = overlay.attributive_overrides(fr_rows)
        italian_keys = set()
        for row_id, cells in changed.items():
            file_name, sub_id = identities[row_id]
            values = values_by_file.setdefault(file_name, {}).setdefault((row_id, sub_id), {})
            for column, text in cells.items():
                index = int(column[4:])
                values[index] = text
                rendered_by_file.get(file_name, {}).pop((row_id, sub_id, index), None)
                italian_keys.add((row_id, sub_id, index))
        # Empty sentinels may be filled on this page, but only by the Italian
        # groups: any other text over an empty French field is dropped.
        for rows in values_by_file.values():
            for (row_id, sub_id), values in rows.items():
                for index in list(values):
                    if (columns[index][0] == 0 and (row_id, sub_id, index) not in italian_keys
                            and fr_rows.get(row_id, {}).get(f"Col_{index}") == ""):
                        values.pop(index)
        block["attributive_cells"] = sum(len(cells) for cells in changed.values())
        return block, {}, True
    selector_columns = sorted(set(overlay.selector_columns(dalamud))
                              | {overlay.article_column(dalamud)})
    singular_position = first + overlay.SHEET_COLUMN_OFFSETS.get(dalamud, 0)
    input_rows = {overlay._row_key(row[0], row[1] if has_sub else ""): row for row in csv_rows}
    entries = program.ledger.get(name, {})
    fixed_columns, cells_by_file, stale = {}, {}, 0
    for _, _, file_name, original in page_sources:
        rows, identities = {}, {}
        for record in _row_records(original, schema):
            for sub in record["subs"]:
                key = overlay._row_key(record["row_id"], sub["sub_id"] if has_sub else "")
                entry = entries.get(key)
                if entry is None or not entry.noun_class:
                    continue
                # A ledger written for another text is not evidence for this one.
                source_row = input_rows.get(key, ())
                singular = source_row[singular_position] if singular_position < len(source_row) else None
                plural = source_row[singular_position+2] if singular_position+2 < len(source_row) else None
                countability = source_row[singular_position+5] if singular_position+5 < len(source_row) else None
                article = source_row[singular_position+7] if singular_position+7 < len(source_row) else None
                pronoun = source_row[singular_position+6] if singular_position+6 < len(source_row) else None
                if not overlay.ledger_entry_matches(entry,singular,plural,countability,article,pronoun):
                    stale += 1
                    continue
                rows[key] = {f"Col_{index}": _decode_value(sub["fixed"], columns, index)
                             for index in selector_columns}
                identities[key] = (record["row_id"], sub["sub_id"])
        for key, cells in overlay.noun_selector_overrides(dalamud, rows, entries).items():
            identity = identities[key]
            indexes = {int(column[4:]) for column in cells}
            if not indexes <= overlay.allowed_fixed_columns(name, key):
                raise ValueError(f"{name} {key}: selettori fuori allowlist")
            values = values_by_file.setdefault(file_name, {}).setdefault(identity, {})
            for column, value in cells.items():
                values[int(column[4:])] = value
            fixed_columns[identity] = frozenset(indexes)
            cells_by_file.setdefault(file_name, []).extend(
                [identity[0], identity[1], index] for index in sorted(indexes))
    block["stale_rows"] = stale
    block["fixed_cells"] = {
        file_name: sorted(cells, key=lambda item: (item[0], -1 if item[1] is None else item[1], item[2]))
        for file_name, cells in sorted(cells_by_file.items())}
    return block, fixed_columns, False


def compile_exd(exh_name, *, target_language="en", _locks_held=False,
                _review_renderer=None, _allow_fr_review=False, overlay_mode="strict"):
    name = exh_name.lower().replace(".exh", "")
    if not re.fullmatch(r'[a-z0-9_]+(?:/[a-z0-9_]+)*', name):
        raise ValueError('Nome foglio non valido')
    target_language = str(target_language).lower()
    if target_language not in ("en", "fr"):
        raise ValueError("Per la compilazione sono supportati gli slot en e fr.")
    # Validated before any lock, directory or output is created. The mode
    # only labels the manifest: compiled bytes are identical in both modes.
    if overlay_mode not in OVERLAY_MODES:
        raise ValueError('overlay_mode non valido: usare "strict" o "incremental".')
    if not _locks_held:
        directories = {(Path(root)/name).parent.resolve() for root in (WORKSPACE_DIR, EXD_DIR)}
        # Snapshot imports hold the workspace lock while establishing their
        # persistent recovery barrier, including for ordinary compilations.
        directories.add(Path(WORKSPACE_DIR).resolve())
        with ExitStack() as stack:
            for directory in sorted(directories):
                directory.mkdir(parents=True, exist_ok=True)
                stack.enter_context(directory_lock(directory))
                if next(directory.glob('.bundle-*/recovery.json'), None) is not None:
                    raise OSError(f'Operazione precedente da recuperare: {directory}')
            return compile_exd(exh_name, target_language=target_language,
                              _locks_held=True, _review_renderer=_review_renderer,
                              _allow_fr_review=_allow_fr_review,
                              overlay_mode=overlay_mode)
    from tag_review.tag_review_store import _ensure_no_pending_import
    _ensure_no_pending_import(Path(WORKSPACE_DIR))
    csv_path, tags_path, meta_path = (os.path.join(WORKSPACE_DIR, f"{name}{suffix}")
                                      for suffix in (".csv", "_tags.json", "_meta.json"))
    if not os.path.exists(csv_path):
        return {"error": "CSV mancante. Caricare o estrarre il file prima della compilazione."}
    inputs = compilation_inputs(name)
    if inputs['.csv'] is None or inputs['_tags.json'] is None:
        return {'error': 'CSV o dizionario tag mancante nella workspace selezionata.'}
    input_hashes = compilation_input_hashes(inputs)
    schema = parse_exh(read_file(f"{name}.exh"))
    technical_columns, canonical_technical = _detect_technical_string_columns(name, schema)
    forced_technical = FORCED_TECHNICAL_STRING_COLUMNS.get(name, frozenset())
    # Tag dictionaries belong to the selected workspace and travel with the CSV.
    # This prevents an unrelated legacy directory from silently changing output.
    tag_source = tags_path
    if not os.path.exists(tag_source):
        return {"error": "Dizionario tag mancante nella workspace selezionata. Rieseguire l'estrazione."}
    tags = json.loads(inputs['_tags.json'].decode('utf-8'))
    with io.StringIO(inputs['.csv'].decode('utf-8-sig'), newline='') as f:
        reader = csv.reader(f); header = next(reader); csv_rows = list(reader)
    has_sub = schema["variant"] == 2
    first = 2 if has_sub else 1
    # When present, *_original.csv is an authoritative source for protected
    # script-string columns. This can repair a prior bad inject even though the
    # currently mounted EXD already contains the translated identifier.
    protected_rows = {}
    original_rows_by_key = {}
    original_rows_aligned = False
    original_csv_path = os.path.join(WORKSPACE_DIR, f"{name}_original.csv")
    if inputs['_original.csv'] is not None:
        with io.StringIO(inputs['_original.csv'].decode('utf-8-sig'), newline='') as handle:
            original_reader = csv.reader(handle)
            original_header = next(original_reader, [])
            original_rows = list(original_reader)
        if original_header == header:
            def csv_key(row):
                return (int(row[0]), int(row[1]) if has_sub else None)
            candidate = {csv_key(row): row for row in original_rows if len(row) >= first}
            current_keys = {csv_key(row) for row in csv_rows if len(row) >= first}
            if set(candidate) == current_keys:
                protected_rows = candidate
                original_rows_by_key = candidate
                original_rows_aligned = True
    bundle_meta = (json.loads(inputs['_meta.json'].decode('utf-8'))
                   if inputs['_meta.json'] is not None else None)
    anchor_language = _bundle_anchor_language(bundle_meta)
    frnoun_check = _frnoun_checker() if anchor_language == "fr" else None
    if anchor_language == "fr":
        if target_language != "fr":
            raise ValueError(FR_ANCHOR_TARGET_ERROR)
        if _allow_fr_review:
            raise ValueError(FR_ANCHOR_BILINGUAL_ERROR)
        if not original_rows_aligned:
            raise ValueError(
                "Overlay su bundle ancorato al francese impossibile: manca _original.csv francese "
                "o non combacia con RowID/SubrowID del CSV italiano."
            )
    if target_language == "fr" and not original_rows_aligned:
        raise ValueError(
            "Overlay francese sicuro impossibile: manca _original.csv o non combacia con RowID/SubrowID. "
            "Eseguire prima il merge con la sorgente inglese verificata."
        )
    if bundle_meta is not None:
        saved_schema = bundle_meta.get('schema')
        if saved_schema is not None:
            for field in ('variant', 'row_size', 'columns'):
                if json.dumps(saved_schema.get(field)) != json.dumps(schema.get(field)):
                    raise ValueError('Schema CSV non compatibile con la patch corrente: eseguire il merge.')
    # Page membership is authoritative only in current EXD data. Old metadata
    # may have the same IDs but route them to obsolete or reassigned pages.
    paired_english_pages = None
    page_sources = list(_page_files(name, schema, target_language))
    if target_language == "fr":
        paired_english_pages = list(_page_files(name, schema, "en"))
        _verify_paired_source_baseline(name, schema, paired_english_pages, page_sources)
    meta_rows = []
    for _, _, file_name, original in page_sources:
        for record in _row_records(original, schema):
            for sub in record['subs']:
                meta_rows.append({'file':file_name, 'row_id':record['row_id'],
                                  'sub_id':sub['sub_id']})
    if len(csv_rows) != len(meta_rows):
        return {"error": "CSV e metadati non hanno lo stesso numero di righe; rieseguire l'estrazione."}
    meta_rows = _align_metadata_by_identity(csv_rows, meta_rows, has_sub)
    # Accept translations produced by the previous exporter: placeholder
    # numbers are presentation IDs, while the raw SeString bytes are stable.
    effective_tags = dict(tags)
    if anchor_language == "fr":
        # No legacy aliasing: the dictionary is the verified FR baseline one
        # (plus allowlisted extensions), and _original.csv is proven against
        # the installed French page byte for byte.
        _verify_fr_anchor_tags(name, tags, bundle_meta)
        english_cells = {}
        for _, _, _, english_page in paired_english_pages:
            for record in _row_records(english_page, schema):
                for sub in record["subs"]:
                    for col_index, (typ, _) in enumerate(schema["columns"]):
                        if typ == 0:
                            english_cells[(record["row_id"], sub["sub_id"], col_index)] = _raw_string(
                                english_page, record, sub["fixed"], schema["columns"], col_index
                            )
        french_cells, french_keys = {}, set()
        for _, _, _, french_page in page_sources:
            for record in _row_records(french_page, schema):
                for sub in record["subs"]:
                    key = (record["row_id"], sub["sub_id"])
                    if key in french_keys:
                        raise ValueError("Identità RowID/SubrowID duplicata nella pagina francese installata.")
                    french_keys.add(key)
                    for col_index, (typ, _) in enumerate(schema["columns"]):
                        if typ == 0:
                            french_cells[key + (col_index,)] = _raw_string(
                                french_page, record, sub["fixed"], schema["columns"], col_index
                            )
        expected_keys = {(int(row[0]), int(row[1]) if has_sub else None) for row in csv_rows}
        if french_keys != expected_keys or set(original_rows_by_key) != french_keys:
            raise ValueError(
                "Le identità RowID/SubrowID del CSV non coincidono con la pagina francese installata."
            )
        for key, source_row in original_rows_by_key.items():
            for col_index, (typ, _) in enumerate(schema["columns"]):
                if typ != 0:
                    continue
                csv_position = first + col_index
                source_text = source_row[csv_position] if csv_position < len(source_row) else ""
                if bytes(compile_sestring(source_text, effective_tags)) != french_cells.get(key + (col_index,)):
                    raise ValueError(
                        "Sorgente _original.csv non coincide byte-per-byte con il francese installato "
                        f"(RowID={key[0]}, SubrowID={key[1]}, colonna={col_index}). "
                        "Riconvertire il bundle dal baseline francese verificato."
                    )
    else:
        # Legacy numbering can collide with current numbering, therefore aliases
        # must replace same-number entries when they are observed in this CSV.
        effective_tags.update(_legacy_tag_aliases(name, schema, csv_rows, meta_rows))
    if target_language == "fr" and anchor_language == "en":
        # The source sidecar is proven against the restored English SqPack
        # before any Italian cell is overlaid onto the French base. This fails
        # closed on stale patch text, moved rows, or unresolvable tag aliases.
        english_cells = {}
        english_keys = set()
        for _, _, _, english_page in paired_english_pages:
            for record in _row_records(english_page, schema):
                for sub in record["subs"]:
                    key = (record["row_id"], sub["sub_id"])
                    english_keys.add(key)
                    for col_index, (typ, _) in enumerate(schema["columns"]):
                        if typ == 0:
                            english_cells[key + (col_index,)] = _raw_string(
                                english_page, record, sub["fixed"], schema["columns"], col_index
                            )
        expected_keys = {(int(row[0]), int(row[1]) if has_sub else None)
                         for row in csv_rows}
        if english_keys != expected_keys:
            raise ValueError("Le identit\u00e0 RowID/SubrowID del CSV non coincidono con la pagina inglese installata.")
        for key, source_row in original_rows_by_key.items():
            for col_index, (typ, _) in enumerate(schema["columns"]):
                if typ != 0:
                    continue
                csv_position = first + col_index
                source_text = source_row[csv_position] if csv_position < len(source_row) else ""
                reconstructed = bytes(compile_sestring(source_text, effective_tags))
                if reconstructed != english_cells.get(key + (col_index,)):
                    raise ValueError(
                        "Sorgente _original.csv non coincide byte-per-byte con l'inglese installato "
                        f"(RowID={key[0]}, SubrowID={key[1]}, colonna={col_index}). "
                        "Eseguire il merge patch e revisionare la cella prima dell'overlay francese."
                    )
        # EN-anchored bundles only: an FR-anchored bundle accepts the
        # .tag-reviews renderer (tag_review_compile, target_language="fr").
        if _review_renderer is not None and not _allow_fr_review:
            raise ValueError(
                "La compilazione FR con revisioni tag selezionate non è ancora supportata: "
                "applicare prima le revisioni al CSV e ricompilare senza overlay di review."
            )
    invalid_cells = set()
    # FR-anchored candidate cells: identity -> (French source, Italian text);
    # cells later resolved by a .tag-reviews record are re-guarded from it.
    fr_anchor_cell_texts = {}
    localized_tag_skips = []
    required_sheets = set()
    lookup_dependencies = {}
    translated_cells = set()
    verified_empty_platform_rows = set()
    # Coverage partition over string cells (see _final_coverage): every cell
    # gets one base class here and, for FR, its final class after any
    # bilingual review. Counting never changes compiled bytes.
    coverage = dict.fromkeys(COVERAGE_KEYS, 0)
    cell_classes = {}
    en_equals_fr_cells = set()
    # page file -> {(row, subrow, column): FR source bytes} (see C3 below).
    identical_candidates = {}
    verified_identical_cells = set()
    unresolvable_skip_cells = set()
    for row_index, row in enumerate(csv_rows):
        for col_index, (typ, _) in enumerate(schema["columns"]):
            if typ == 0 and first + col_index < len(row):
                missing_tokens = [token for token in
                                  re.findall(r"\{(\d+)\}", row[first + col_index])
                                  if token not in effective_tags]
                if missing_tokens:
                    # Preserve the original binary SeString instead of
                    # emitting literal {1234} text into the game client.
                    invalid_cells.add((row_index, col_index))
                    if target_language == "fr":
                        identity = (int(row[0]), int(row[1]) if has_sub else None)
                        source_row = original_rows_by_key.get(identity)
                        source_position = first + col_index
                        source_text = (source_row[source_position]
                                       if source_row and source_position < len(source_row) else None)
                        if source_text is not None and row[source_position] != source_text:
                            unresolvable_skip_cells.add((row_index, col_index))
                            localized_tag_skips.append({
                                "row_id": identity[0], "subrow_id": identity[1],
                                "column": col_index,
                                "reason": f"Placeholder non risolvibile: {{{missing_tokens[0]}}}.",
                                "reason_code": "unresolvable_placeholder",
                                "macros": [], "dependency": None,
                            })
    target_raw_cells = {}
    if target_language == "fr":
        for _, _, page_name, page_data in page_sources:
            for record in _row_records(page_data, schema):
                for sub in record["subs"]:
                    for col_index, (typ, _) in enumerate(schema["columns"]):
                        if typ == 0:
                            target_raw_cells[(page_name, record["row_id"],
                                              sub["sub_id"], col_index)] = _raw_string(
                                page_data, record, sub["fixed"], schema["columns"], col_index
                            )
    values_by_file = {}
    rendered_by_file = {}
    if name == "platform" and target_language == "fr":
        for row, meta in zip(csv_rows, meta_rows):
            identity = (int(meta["row_id"]), meta["sub_id"])
            source_row = original_rows_by_key.get(identity)
            if source_row is None:
                continue
            for col_index, (typ, _) in enumerate(schema["columns"]):
                if typ != 0 or first + col_index >= len(source_row):
                    continue
                target_raw = target_raw_cells.get(
                    (meta["file"], int(meta["row_id"]), meta["sub_id"], col_index))
                # Same proof in both anchors: the English cell is empty
                # (EN-anchored: its proven _original text; FR-anchored: the
                # installed EN page) and the French slot is an empty sentinel.
                english_empty = (english_cells.get(identity + (col_index,)) == b"\x00"
                                 if anchor_language == "fr"
                                 else source_row[first + col_index] == "")
                if english_empty and target_raw == b"\x00":
                    verified_empty_platform_rows.add(int(meta["row_id"]))
    for row_index, (row, meta) in enumerate(zip(csv_rows, meta_rows)):
        identity = (int(meta["row_id"]), meta["sub_id"])
        source_row = original_rows_by_key.get(identity)
        for i, (typ, _) in enumerate(schema["columns"]):
            if typ != 0:
                continue
            coverage["text_cells"] += 1
            cell_key = identity + (i,)
            # A protected technical cell is rewritten from its protected value
            # and counted as technical, unless it carries an (inject-blocking)
            # unresolvable-placeholder skip: then it is counted once, as skip.
            if i in technical_columns and (row_index, i) not in unresolvable_skip_cells:
                coverage["technical"] += 1
                cell_classes[cell_key] = "technical"
                continue
            cell_text = row[first + i] if first + i < len(row) else ""
            if target_language == "fr" and (
                    source_row is None or first + i >= len(source_row)
                    or not cell_text.strip() or cell_text == source_row[first + i]):
                coverage["untranslated_it"] += 1
                cell_classes[cell_key] = "untranslated_it"
                english_raw = english_cells.get(identity + (i,))
                french_raw = target_raw_cells.get((meta["file"], identity[0], identity[1], i))
                if english_raw is not None and english_raw == french_raw:
                    coverage["en_equals_fr"] += 1
                    en_equals_fr_cells.add(cell_key)
                    # Lookup closure (C3): a non-empty cell whose Italian text
                    # is the French source and whose EN and FR bytes coincide
                    # (IT = EN = FR) is already correct; its compiled bytes are
                    # proven equal to the FR source after rendering. Plain text
                    # only (no 0x02 SeString macro) and Variant 1 sheets only
                    # (subrow None): anything else keeps the per-cell rule.
                    if (not has_sub and source_row is not None
                            and first + i < len(source_row)
                            and cell_text.strip() and cell_text == source_row[first + i]
                            and french_raw not in (None, b"\x00")
                            and b"\x02" not in french_raw):
                        identical_candidates.setdefault(meta["file"], {})[cell_key] = french_raw
                continue
            coverage["candidate_cells"] += 1
            cell_classes[cell_key] = "candidate"
            if (row_index, i) in invalid_cells:
                coverage["unresolvable_placeholder"] += 1
                cell_classes[cell_key] = "unresolvable_placeholder"
            elif target_language == "fr" and target_raw_cells.get(
                    (meta["file"], identity[0], identity[1], i)) == b"\x00":
                coverage["empty_fr_target"] += 1
                cell_classes[cell_key] = "empty_fr_target"
        values = {
            i: value for i, value in enumerate(row[first:], start=0)
            if (row_index, i) not in invalid_cells
            and i < len(schema["columns"])
            and schema["columns"][i][0] == 0
            and i not in technical_columns
            and (target_language == "en" or (
                source_row is not None
                and first + i < len(source_row)
                and bool(value.strip())
                and value != source_row[first + i]
            ))
        }
        if target_language == "fr" and source_row is not None:
            for i, value in list(values.items()):
                source_position = first + i
                source_text = source_row[source_position] if source_position < len(source_row) else ""
                # value != source_text is already guaranteed by the comprehension above.
                unknown = [token for token in re.findall(r"\{(\d+)\}", value)
                           if token not in effective_tags]
                if unknown:
                    raise ValueError(
                        f"Tag non risolvibile in overlay FR: RowID={meta['row_id']}, "
                        f"SubrowID={meta['sub_id']}, colonna={i}, tag={unknown[0]}"
                    )
                cell = (meta["file"], int(meta["row_id"]), meta["sub_id"], i)
                target_raw = target_raw_cells.get(cell)
                if target_raw is None:
                    raise ValueError("Cella EXD francese non trovata per l'overlay tradotto.")
                if target_raw == b"\x00":
                    continue
                if anchor_language == "fr":
                    fr_anchor_cell_texts[(int(meta["row_id"]), meta["sub_id"], i)] = (source_text, value)
                try:
                    if anchor_language == "fr":
                        # Policy R against the French source; the Italian keeps
                        # the FR dictionary payloads, so it renders directly.
                        local_tags = _fr_anchored_cell_guard(
                            source_text, value, effective_tags,
                            frnoun=frnoun_check and frnoun_check(
                                name, int(meta["row_id"]), meta["sub_id"], i, value))
                    else:
                        local_tags = _localized_tag_map(source_text, target_raw, value, effective_tags)
                except ValueError as exc:
                    values.pop(i, None)
                    dependency = getattr(exc, "dependency", None)
                    localized_tag_skips.append({
                        "row_id": int(meta["row_id"]), "subrow_id": meta["sub_id"],
                        "column": i, "reason": str(exc),
                        "reason_code": getattr(exc, "reason_code", "unclassified"),
                        "macros": list(getattr(exc, "macros", ())),
                        "dependency": dict(dependency) if isinstance(dependency, dict) else None,
                    })
                    continue
                for dependency in _sheet_lookup_dependency_records(local_tags):
                    required_sheets.add(dependency["sheet"])
                    lookup_dependencies[json.dumps(dependency, sort_keys=True)] = dependency
                translated_cells.add((int(meta["row_id"]), meta["sub_id"], i))
                rendered_by_file.setdefault(meta["file"], {})[
                    (int(meta["row_id"]), meta["sub_id"], i)
                ] = bytes(compile_sestring(
                    _drop_nbsp_before_punctuation(value, effective_tags), effective_tags)
                    if anchor_language == "fr" else compile_sestring(value, local_tags))
        protected = protected_rows.get((int(meta["row_id"]), meta["sub_id"]))
        for i in technical_columns:
            position = first + i
            canonical = canonical_technical.get(
                (int(meta["row_id"]), meta["sub_id"], i)
            )
            if i in forced_technical:
                if canonical is None:
                    raise ValueError(
                        f"Valore tecnico canonico assente: {name}, riga {meta['row_id']}, colonna {i}."
                    )
                values[i] = canonical
            elif protected and position < len(protected):
                values[i] = protected[position]
            elif canonical is not None:
                values[i] = canonical
        values_by_file.setdefault(meta["file"], {})[(int(meta["row_id"]), meta["sub_id"])] = values
    italian_attributive, fixed_columns, allow_empty_sentinels = None, {}, False
    if target_language == "fr":
        italian_attributive, fixed_columns, allow_empty_sentinels = _italian_attributive_overlay(
            name, schema, page_sources, values_by_file, rendered_by_file, csv_rows, first, has_sub)
    compiled, files, byte_audit = [], [], []
    source_hashes, output_hashes = {}, {}
    prepared_outputs = {}
    reviewed_outputs, review_provenance = None, None
    if _review_renderer is not None:
        # Internal trusted adapter, not a callable supplied by HTTP clients.
        # Runs while workspace/output locks are held, after legacy aliases and
        # technical-column protection have been resolved.
        reviewed_outputs, review_provenance = _review_renderer(
            name=name, game_version=_game_version(), schema=schema,
            effective_tags=effective_tags, technical_columns=technical_columns,
            pages=[(f, raw, values_by_file.get(f, {})) for _, _, f, raw in page_sources],
            base_rendered_by_file=rendered_by_file)
        if set(reviewed_outputs) != {f for _, _, f, _ in page_sources}:
            raise ValueError('Le revisioni non coprono esattamente le pagine del foglio.')
        if target_language == "fr" and _allow_fr_review:
            # A bilingual decision resolves only its reviewed cells; unrelated
            # unsafe overlays must remain visible and continue to block inject.
            reviewed = review_provenance.get("compiled_identities") if isinstance(review_provenance, dict) else None
            if not isinstance(reviewed, list):
                raise ValueError("Provenienza bilingue priva delle identità compilate.")
            reviewed_keys = {tuple(item) for item in reviewed
                             if isinstance(item, list) and len(item) == 3}
            if len(reviewed_keys) != len(reviewed):
                raise ValueError("Identità bilingue compilata non valida.")
            localized_tag_skips = [item for item in localized_tag_skips
                                    if (item["row_id"], item["subrow_id"], item["column"]) not in reviewed_keys]
        elif anchor_language == "fr":
            # .tag-reviews records over an FR-anchored bundle resolve only the
            # French text leaves of their cells: any other skip stays.
            reviewed_keys = _review_identity_set(review_provenance, "compiled_identities")
            if (not isinstance(review_provenance, dict)
                    or not isinstance(review_provenance.get("compiled_identities"), list)
                    or len(reviewed_keys) != len(review_provenance["compiled_identities"])
                    or _review_identity_set(review_provenance, "excluded_identities")):
                raise ValueError("Provenienza delle revisioni FR priva di identità compilate valide.")
            skip_reasons = {(item["row_id"], item["subrow_id"], item["column"]): item["reason_code"]
                            for item in localized_tag_skips}
            for key in reviewed_keys:
                if key not in fr_anchor_cell_texts:
                    raise ValueError(f"Revisione FR su cella non candidata all'overlay italiano: {key}.")
                if skip_reasons.get(key, "embedded_text_unreviewed") != "embedded_text_unreviewed":
                    raise ValueError(
                        f"Revisione FR su cella bloccata ({skip_reasons[key]}): {key}.")
                for dependency in _sheet_lookup_dependency_records(
                        _fr_anchored_cell_guard(
                            *fr_anchor_cell_texts[key], effective_tags, embedded_reviewed=True,
                            frnoun=frnoun_check and frnoun_check(
                                name, *key, fr_anchor_cell_texts[key][1]))):
                    required_sheets.add(dependency["sheet"])
                    lookup_dependencies[json.dumps(dependency, sort_keys=True)] = dependency
            localized_tag_skips = [item for item in localized_tag_skips
                                   if (item["row_id"], item["subrow_id"], item["column"]) not in reviewed_keys]
    for _, _, file_name, original in page_sources:
        values = values_by_file.get(file_name, {})
        if reviewed_outputs is not None:
            output = reviewed_outputs[file_name]
        elif target_language == "fr":
            output = _compile_page(original, schema, values, effective_tags,
                                   rendered_strings=rendered_by_file.get(file_name),
                                   **({"allow_empty_sentinel_overrides": True}
                                      if allow_empty_sentinels else {}))
        else:
            output = _compile_page(original, schema, values, effective_tags)
        # Fail closed before anything is written: reviewed pages come from a
        # separate renderer and every page must stay structurally faithful.
        try:
            _verify_compiled_page_structure(original, output, schema, fixed_columns)
        except CompiledPageStructureError as exc:
            raise CompiledPageStructureError(f"{file_name}: {exc}") from exc
        if fixed_columns:
            _verify_italian_attributive_output(output, schema, values, fixed_columns)
        verified_identical_cells.update(
            _verify_identical_cells(output, schema, identical_candidates.get(file_name)))
        destination = os.path.join(EXD_DIR, file_name)
        if not re.fullmatch(re.escape(name) + rf'_[0-9]+(?:_{target_language})?\.exd', file_name):
            raise ValueError(f'Pagina estranea al foglio: {file_name}')
        prepared_outputs[os.path.basename(file_name)] = output
        compiled.append(destination); files.append(file_name)
        source_hashes[file_name] = hashlib.sha256(original).hexdigest()
        output_hashes[file_name] = hashlib.sha256(output).hexdigest()
        delta = len(output) - len(original)
        byte_audit.append({
            "file": file_name,
            "original_bytes": len(original),
            "translated_bytes": len(output),
            "delta_bytes": delta,
            "changed": delta != 0,
            "warning": (f"Dimensione EXD variata di {delta:+d} byte: verificare la compatibilità."
                        if delta else "")
        })
    manifest_path = os.path.join(EXD_DIR, f"{name}.manifest.json")
    verify_compilation_inputs(name, {'input_sha256': input_hashes, 'tag_review': review_provenance})
    compiled_translation_cells = _compiled_translation_identities(
        translated_cells, review_provenance)
    identical_cells = [list(item) for item in sorted(
        verified_identical_cells - set(compiled_translation_cells),
        key=lambda item: (item[0], -1 if item[1] is None else item[1], item[2]))]
    reviewed_identities =(review_provenance.get("compiled_identities")
                           if isinstance(review_provenance, dict) else None)
    coverage["reviewed"] = len(reviewed_identities) if isinstance(reviewed_identities, list) else 0
    coverage["translated"] = len(compiled_translation_cells)
    coverage["skipped"] = len(localized_tag_skips)
    if target_language == "fr":
        coverage = _final_coverage(coverage, cell_classes, en_equals_fr_cells,
                                   localized_tag_skips, compiled_translation_cells,
                                   review_provenance)
    skip_reason_counts = _skip_reason_counts(localized_tag_skips)
    deferred_dependencies = _deferred_dependencies(localized_tag_skips)
    # Only FR-anchored manifests carry the anchor fields: every other
    # manifest keeps exactly its historic keys.
    anchor_fields = {}
    if anchor_language == "fr":
        from server_tools.translation_schema import POLICY_FR_ANCHORED_V1
        anchor_fields = {"csv_source_language": "fr", "placeholder_policy": POLICY_FR_ANCHORED_V1}
    os.makedirs(os.path.dirname(manifest_path), exist_ok=True)
    prepared_outputs[os.path.basename(manifest_path)] = json.dumps({
            "format": 2,
            "sheet": name,
            "game_version": _game_version(),
            "target_language": target_language,
            "schema_sha256": hashlib.sha256(read_file(f"{name}.exh")).hexdigest(),
            "files": files,
            "source_sha256": source_hashes,
            "output_sha256": output_hashes,
            "input_sha256": input_hashes,
            "tag_review": review_provenance,
            "localized_tag_skips": localized_tag_skips,
            "required_sheets": sorted(required_sheets),
            "dependency_certificate_version": 1,
            "lookup_dependencies": [lookup_dependencies[key]
                                    for key in sorted(lookup_dependencies)],
            "translated_cells": [list(item) for item in sorted(
                compiled_translation_cells, key=lambda item: (item[0],
                    -1 if item[1] is None else item[1], item[2]))],
            "verified_empty_platform_rows": sorted(verified_empty_platform_rows),
            "verified_identical_cells": identical_cells,
            "overlay_mode": overlay_mode,
            "coverage_certificate_version": 1,
            "coverage": coverage,
            "skip_reason_counts": skip_reason_counts,
            "deferred_dependencies": deferred_dependencies,
            **anchor_fields,
            **({"italian_attributive": italian_attributive} if italian_attributive is not None else {}),
        }, indent=2).encode('utf-8')
    _replace_locked(Path(manifest_path).parent, prepared_outputs)
    changed_pages = sum(item["changed"] for item in byte_audit)
    return {"success": True, "size": sum(os.path.getsize(p) for p in compiled),
            "files": files, "pages": len(files), "variant": schema["variant"],
            "target_language": target_language,
            "byte_audit": byte_audit, "changed_pages": changed_pages,
            "localized_tag_skips": localized_tag_skips,
            "required_sheets": sorted(required_sheets),
            "lookup_dependencies": [lookup_dependencies[key]
                                    for key in sorted(lookup_dependencies)],
            "translated_cells": [list(item) for item in sorted(
                compiled_translation_cells, key=lambda item: (item[0],
                    -1 if item[1] is None else item[1], item[2]))],
            "verified_empty_platform_rows": sorted(verified_empty_platform_rows),
            "verified_identical_cells": identical_cells,
            "overlay_mode": overlay_mode,
            "coverage_certificate_version": 1,
            "coverage": dict(coverage),
            "skip_reason_counts": dict(skip_reason_counts),
            "deferred_dependencies": [dict(item) for item in deferred_dependencies],
            "tag_review": review_provenance,
            "protected_columns": sorted(technical_columns),
            "protected_column_count": len(technical_columns),
            **anchor_fields,
            **({"italian_attributive": italian_attributive} if italian_attributive is not None else {})}


COVERAGE_KEYS = ("text_cells", "candidate_cells", "translated", "reviewed", "skipped",
                 "untranslated_it", "empty_fr_target", "unresolvable_placeholder",
                 "technical", "en_equals_fr", "excluded_review")


def _review_identity_set(review_provenance, field):
    """Identities listed by a bilingual review provenance, as tuples."""
    if not isinstance(review_provenance, dict):
        return set()
    items = review_provenance.get(field, [])
    if not isinstance(items, list):
        raise ValueError(f"Provenienza bilingue: {field} non valido.")
    keys = set()
    for item in items:
        if (not isinstance(item, list) or len(item) != 3
                or type(item[0]) is not int
                or (item[1] is not None and type(item[1]) is not int)
                or type(item[2]) is not int):
            raise ValueError(f"Provenienza bilingue: {field} non valido.")
        keys.add(tuple(item))
    return keys


def _final_coverage(coverage, cell_classes, en_equals_fr_cells, skips,
                    compiled_translation_cells, review_provenance):
    """FR coverage partition computed after the bilingual review is applied.

    Every string cell is counted exactly once, by precedence: technical,
    reviewed (``tag_review.compiled_identities``), skipped (any remaining
    ``localized_tag_skips`` entry), untranslated_it, excluded_review
    (``tag_review.excluded_identities``: the cell keeps its FR bytes),
    empty_fr_target, translated. Hence ``text_cells = technical +
    untranslated_it + candidate_cells`` and ``candidate_cells = translated +
    reviewed + skipped + empty_fr_target + excluded_review``;
    ``unresolvable_placeholder`` and ``en_equals_fr`` are the subsets of
    ``skipped`` and ``untranslated_it`` with that reason. A reviewed cell
    that was also translated stays in ``translated_cells`` (lookup closure)
    but is counted only as reviewed.
    """
    reviewed = _review_identity_set(review_provenance, "compiled_identities")
    excluded = _review_identity_set(review_provenance, "excluded_identities")
    if reviewed & excluded:
        raise ValueError("Provenienza bilingue: identità sia revisionata sia esclusa.")
    skip_keys = {(item["row_id"], item["subrow_id"], item["column"]) for item in skips}
    final = dict.fromkeys(COVERAGE_KEYS, 0)
    final["text_cells"] = coverage["text_cells"]
    for key, base in cell_classes.items():
        if base == "technical":
            final["technical"] += 1
            continue
        if key in reviewed:
            category = "reviewed"
        elif key in skip_keys:
            category = "skipped"
            if base == "unresolvable_placeholder":
                final["unresolvable_placeholder"] += 1
        elif base == "untranslated_it":
            category = "untranslated_it"
            if key in en_equals_fr_cells:
                final["en_equals_fr"] += 1
        elif key in excluded:
            category = "excluded_review"
        elif base == "empty_fr_target":
            category = "empty_fr_target"
        elif base == "candidate" and key in compiled_translation_cells:
            category = "translated"
        else:
            raise ValueError(f"Certificato di copertura incoerente: cella {key} non classificata.")
        final[category] += 1
        if category != "untranslated_it":
            final["candidate_cells"] += 1
    if (final["skipped"] != len(skips)
            or final["translated"] != len(set(compiled_translation_cells) - reviewed)):
        raise ValueError("Certificato di copertura incoerente: conteggi non partizionati.")
    return final


def _skip_dependency_key(dependency):
    return json.dumps(dependency, sort_keys=True, separators=(",", ":"))


def _deferred_dependencies(skips):
    """Distinct deferred dependencies of typed skips, in canonical order."""
    found = {}
    for item in skips:
        dependency = item.get("dependency") if isinstance(item, dict) else None
        if isinstance(dependency, dict):
            found[_skip_dependency_key(dependency)] = dependency
    return [found[key] for key in sorted(found)]


def _skip_reason_counts(skips):
    counts = {}
    for item in skips:
        code = item.get("reason_code", "unclassified") if isinstance(item, dict) else "unclassified"
        counts[code] = counts.get(code, 0) + 1
    return {key: counts[key] for key in sorted(counts)}


def _validate_coverage_certificate(manifest):
    """Check the coverage certificate of a compiled manifest (version 1).

    Mirrors ``_validate_dependency_certificate``: pure manifest checks, no
    game data. Counters must be non-negative ints, ``skipped`` must equal the
    number of ``localized_tag_skips`` and ``translated`` the number of
    ``translated_cells`` not also reviewed; the counters must form the
    partition documented in ``_final_coverage`` (for FR manifests also the
    candidate split and ``unresolvable_placeholder`` = its reason count);
    every skip needs a registered ``reason_code`` and the per-reason counts
    and deferred dependencies must match the skips.
    """
    if (not isinstance(manifest, dict)
            or type(manifest.get("coverage_certificate_version")) is not int
            or manifest.get("coverage_certificate_version") != 1):
        return False
    coverage = manifest.get("coverage")
    skips = manifest.get("localized_tag_skips")
    cells = manifest.get("translated_cells")
    counts = manifest.get("skip_reason_counts")
    deferred = manifest.get("deferred_dependencies")
    if (not isinstance(coverage, dict) or set(coverage) != set(COVERAGE_KEYS)
            or any(type(coverage[key]) is not int or coverage[key] < 0 for key in COVERAGE_KEYS)
            or not isinstance(skips, list) or not isinstance(cells, list)
            or not isinstance(counts, dict) or not isinstance(deferred, list)):
        return False
    try:
        reviewed = _review_identity_set(manifest.get("tag_review"), "compiled_identities")
        translated_keys = {tuple(item) for item in cells}
    except (ValueError, TypeError):
        return False
    if (coverage["skipped"] != len(skips)
            or coverage["translated"] != len(translated_keys - reviewed)):
        return False
    # Partition invariants (see _final_coverage).
    if (coverage["text_cells"] != (coverage["technical"] + coverage["untranslated_it"]
                                   + coverage["candidate_cells"])
            or coverage["en_equals_fr"] > coverage["untranslated_it"]):
        return False
    if (manifest.get("target_language", "fr") == "fr"
            and (coverage["candidate_cells"] != (
                    coverage["translated"] + coverage["reviewed"] + coverage["skipped"]
                    + coverage["empty_fr_target"] + coverage["excluded_review"])
                 or coverage["unresolvable_placeholder"] != (
                    counts.get("unresolvable_placeholder", 0)
                    if isinstance(counts, dict) else -1))):
        return False
    for item in skips:
        if (not isinstance(item, dict)
                or item.get("reason_code") not in SKIP_REASON_CODES
                or not isinstance(item.get("macros", []), list)
                or any(not isinstance(macro, str) for macro in item.get("macros", []))
                or not (item.get("dependency") is None or isinstance(item.get("dependency"), dict))):
            return False
    if any(key not in SKIP_REASON_CODES or type(value) is not int or value <= 0
           for key, value in counts.items()):
        return False
    if counts != _skip_reason_counts(skips):
        return False
    if (any(not isinstance(item, dict) for item in deferred)
            or deferred != _deferred_dependencies(skips)):
        return False
    return True


def _compiled_translation_identities(translated_cells, review_provenance):
    """Return only translated identities actually eligible for the EXD output."""
    compiled = set(translated_cells)
    if not isinstance(review_provenance, dict):
        return compiled
    excluded = review_provenance.get("excluded_identities", [])
    if not isinstance(excluded, list):
        raise ValueError("Provenienza bilingue: identità escluse non valide.")
    excluded_keys = set()
    for identity in excluded:
        if (not isinstance(identity, list) or len(identity) != 3
                or type(identity[0]) is not int
                or (identity[1] is not None and type(identity[1]) is not int)
                or type(identity[2]) is not int or identity[2] < 0):
            raise ValueError("Provenienza bilingue: identità esclusa non valida.")
        excluded_keys.add(tuple(identity))
    compiled.difference_update(excluded_keys)
    return compiled


def audit_translation_pipeline():
    """Read-only audit of every text-bearing sheet in the installed patch.

    This deliberately discovers sheets from the game's current ``root.exl``.
    It therefore also detects new schemas/pages introduced by a future patch,
    rather than certifying only a hard-coded list from an older build.
    """
    issues = []
    issue_total = 0
    counts = {
        "root_sheets": 0, "indexed_exh": 0, "text_sheets": 0, "pages": 0,
        "rows": 0, "subrows": 0, "string_fields": 0,
    }
    categories = {}

    def report(sheet, detail):
        nonlocal issue_total
        issue_total += 1
        if len(issues) < 200:
            issues.append({"sheet": sheet, "detail": str(detail)})

    try:
        root_names = _root_sheet_names()
        counts["root_sheets"] = len(root_names)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        root_names = []
        report("root.exl", exc)
    names = available_exh_names()
    counts["indexed_exh"] = len(names)
    missing_from_indexes = sorted(set(root_names) - set(names))
    for name in missing_from_indexes:
        report(name, "EXH dichiarato in root.exl ma assente dagli indici SQPACK")
    for name in names:
        try:
            exh = read_file(f"{name}.exh")
            schema = parse_exh(exh)
            string_columns = [i for i, (typ, _) in enumerate(schema["columns"]) if typ == 0]
            if not string_columns:
                continue
            counts["text_sheets"] += 1
            category = translation_category(name)
            categories[category] = categories.get(category, 0) + 1
            for col_index, (typ, offset) in enumerate(schema["columns"]):
                width = _field_width(schema["columns"], col_index, schema["row_size"])
                if typ not in TYPE_WIDTH and not 0x19 <= typ <= 0x20:
                    report(name, f"Tipo colonna EXH sconosciuto 0x{typ:02X}")
                if offset + width > schema["row_size"]:
                    report(name, f"Colonna {col_index} oltre la dimensione riga")
            pages = _page_files(name, schema)
            if len(pages) != schema["page_count"]:
                report(name, f"Trovate {len(pages)} pagine su {schema['page_count']}")
            for _, _, file_name, exd in pages:
                target = _index_entry(file_name)
                target2 = _index2_entry(file_name, target[0]) if target else None
                if target is None:
                    report(name, f"{file_name}: voce index assente")
                elif target2 is None:
                    report(name, f"{file_name}: voce index2 assente")
                elif (target[2], target[3]) != (target2[1], target2[2]):
                    report(name, f"{file_name}: index e index2 non coincidono")
                records = _row_records(exd, schema)
                counts["pages"] += 1
                counts["rows"] += len(records)
                for record in records:
                    counts["subrows"] += len(record["subs"])
                    for sub in record["subs"]:
                        for col_index in string_columns:
                            _raw_string(exd, record, sub["fixed"], schema["columns"], col_index)
                            counts["string_fields"] += 1
        except (OSError, TypeError, ValueError, struct.error) as exc:
            report(name, exc)
    return {
        "success": issue_total == 0,
        "game_version": _game_version(),
        "counts": counts,
        "categories": dict(sorted(categories.items())),
        "issue_count": issue_total,
        "issues": issues,
        "issues_truncated": issue_total > len(issues),
    }


def _make_dat_entry(raw):
    chunks = [raw[i:i + 16000] for i in range(0, len(raw), 16000)] or [b""]
    infos, blocks, block_offset = [], bytearray(), 0
    for chunk in chunks:
        obj = zlib.compressobj(wbits=-15); compressed = obj.compress(chunk) + obj.flush()
        use_raw = len(compressed) >= len(chunk)
        if use_raw:
            # Nel writer SQPACK il blocco raw usa 32000 come sentinel nel
            # campo CompressedSize. Il payload deve quindi essere esteso fino
            # a quel limite; scrivere la sola dimensione reale (24/36 byte
            # per alcune pagine Item) produce EXD che il client può rifiutare
            # con un crash all'avvio.
            c_size = 32000
            payload = chunk + bytes(c_size - len(chunk))
        else:
            payload = compressed
            c_size = len(payload)
        pad = (128 - ((16 + c_size) % 128)) % 128
        infos.append((block_offset, 16 + c_size + pad, len(chunk)))
        blocks.extend(struct.pack("<IIII", 16, 0, c_size, len(chunk)))
        blocks.extend(payload); blocks.extend(bytes(pad)); block_offset += 16 + c_size + pad
    base = 24 + 8 * len(infos); header_len = base + ((128 - base % 128) % 128)
    header = struct.pack("<III", header_len, 2, len(raw)) + struct.pack("<II", (header_len + len(blocks)) // 128, len(blocks) // 128) + struct.pack("<I", len(infos))
    header += b"".join(struct.pack("<IHH", *item) for item in infos)
    header += bytes(header_len - len(header))
    return header + blocks


def _validate_dat_entry(entry, expected_raw):
    """Decode a generated Type-2 entry and verify every block before inject."""
    if len(entry) < 24:
        return False, "Entry SQPACK troppo corta."
    try:
        header_len, entry_type, raw_size = struct.unpack_from("<III", entry, 0)
        block_count = struct.unpack_from("<I", entry, 0x14)[0]
        if entry_type != 2 or raw_size != len(expected_raw) or header_len < 24:
            return False, "Header Type-2 non coerente."
        result = bytearray()
        for i in range(block_count):
            block_offset, _, declared_raw = struct.unpack_from("<IHH", entry, 0x18 + i * 8)
            absolute = header_len + block_offset
            block_header, _, compressed_size, uncompressed_size = struct.unpack_from(
                "<IIII", entry, absolute
            )
            if block_header != 16 or declared_raw != uncompressed_size:
                return False, f"Blocco {i}: header o dimensione dichiarata non validi."
            payload_start = absolute + block_header
            if compressed_size == 32000:
                chunk = entry[payload_start:payload_start + uncompressed_size]
            else:
                payload = entry[payload_start:payload_start + compressed_size]
                try:
                    chunk = zlib.decompress(payload, -15)
                except zlib.error:
                    chunk = zlib.decompress(payload)
            if len(chunk) != uncompressed_size:
                return False, f"Blocco {i}: decompressione di dimensione errata."
            result.extend(chunk)
        if bytes(result) != expected_raw:
            return False, "Roundtrip dei blocchi SQPACK non corrispondente."
        return True, ""
    except (struct.error, zlib.error, ValueError) as exc:
        return False, f"Entry SQPACK non valida: {exc}"


def _game_version():
    game_dir = os.path.dirname(os.path.dirname(SQPACK_DIR))
    version_path = os.path.join(game_dir, "ffxivgame.ver")
    try:
        with open(version_path, encoding="ascii") as handle:
            value = handle.read().strip("\x00\r\n ")
        return value or "unknown"
    except OSError:
        return "unknown"


def game_version():
    """Return the exact version declared by the selected FFXIV install."""
    return _game_version()


_INJECT_BLOCKING_PROCESS_NAMES = frozenset({
    "ffxiv_dx11.exe", "ffxivboot.exe", "ffxivboot64.exe", "ffxivlauncher.exe",
    "ffxivlauncher64.exe", "xivlauncher.exe", "xivlauncher", "xivlauncher.core.exe",
})


def _is_inject_blocking_process(name):
    return os.path.basename(str(name).strip()).casefold() in _INJECT_BLOCKING_PROCESS_NAMES


def _running_ffxiv_processes():
    """Return FFXIV and XIVLauncher processes that make live SQPACK writes unsafe."""
    if os.name == "nt":
        result = subprocess.run(
            ["tasklist", "/FO", "CSV", "/NH"],
            capture_output=True, text=True, timeout=5, check=False,
        )
        if result.returncode:
            raise OSError(result.stderr.strip() or "tasklist non ha verificato i processi.")
        matches = []
        for row in csv.reader(io.StringIO(result.stdout)):
            if len(row) >= 2 and _is_inject_blocking_process(row[0]):
                matches.append(row[1].strip())
        return matches

    proc_root = Path("/proc")
    if proc_root.is_dir():
        matches = []
        for entry in proc_root.iterdir():
            if not entry.name.isdigit():
                continue
            try:
                command = (entry / "cmdline").read_bytes().split(b"\0")
                process_name = (entry / "comm").read_text(encoding="utf-8").strip()
            except (FileNotFoundError, ProcessLookupError):
                continue  # Process exited while the process table was being read.
            except PermissionError as exc:
                raise OSError("Permessi insufficienti per verificare se FFXIV e' aperto.") from exc
            candidates = [process_name]
            candidates.extend(os.path.basename(os.fsdecode(arg)) for arg in command if arg)
            if any(_is_inject_blocking_process(name) for name in candidates):
                matches.append(entry.name)
        return matches

    result = subprocess.run(
        ["ps", "-A", "-o", "comm="], capture_output=True, text=True,
        timeout=5, check=False,
    )
    if result.returncode:
        raise OSError(result.stderr.strip() or "ps non ha verificato i processi.")
    return [name.strip() for name in result.stdout.splitlines()
            if _is_inject_blocking_process(name)]


def _inject_process_error():
    try:
        processes = _running_ffxiv_processes()
    except (OSError, subprocess.SubprocessError) as exc:
        return f"Inject bloccato: impossibile verificare se il gioco e' chiuso ({exc})."
    if processes:
        return "Inject bloccato: chiudi FINAL FANTASY XIV e XIVLauncher prima di modificare gli SQPACK."
    return ""


INJECT_MIN_FREE_BYTES = 2 * 1024 ** 3
INJECT_NOT_WRITABLE_ERROR = ("Studio non elevato o file di gioco non scrivibili: "
                             "avviare lo Studio come amministratore.")
WRITABLE_PROBE_NOT_RUN = "non eseguito nel preflight"


def _existing_directory(path):
    """Nearest existing directory for ``path`` (disk_usage needs one)."""
    current = Path(os.path.abspath(path or "."))
    if current.is_file():
        current = current.parent
    while not current.is_dir() and current.parent != current:
        current = current.parent
    return str(current)


def _inject_disk_space(path=None):
    """Free space on the disk holding ``path`` (the game's SQPACK by default)."""
    directory = _existing_directory(path or SQPACK_DIR)
    report = {"path": directory, "free_bytes": None,
              "required_bytes": INJECT_MIN_FREE_BYTES, "sufficient": False}
    try:
        report["free_bytes"] = int(shutil.disk_usage(directory).free)
    except OSError as exc:
        report["error"] = f"Spazio libero non verificabile sul disco del gioco ({exc})."
        return report
    report["sufficient"] = report["free_bytes"] >= INJECT_MIN_FREE_BYTES
    return report


def _probe_writable(path):
    """Open a game file for writing without writing; restore its size if it moved."""
    before = os.path.getsize(path)
    mode = "ab" if re.search(r"\.dat\d+$", os.path.basename(path), re.IGNORECASE) else "r+b"
    with open(path, mode):
        pass  # Opening for write is the probe; nothing is written, the handle is discarded.
    after = os.path.getsize(path)
    if after != before:
        with open(path, "r+b") as handle:
            handle.truncate(before)
        raise OSError(f"La dimensione di {os.path.basename(path)} e' cambiata durante la "
                      "verifica di scrivibilita'; dimensione originale ripristinata.")


def _inject_precheck(paths):
    """Pre-write checks for the SQPACK files of an inject.

    Returns "" when every file opens for writing (DAT in append, index/index2
    in r+b, nothing written) and the game disk has at least 2 GiB free;
    otherwise a named error. Missing files are never created.
    """
    paths = list(dict.fromkeys(os.fspath(path) for path in paths))
    for path in paths:
        name = os.path.basename(path)
        if not os.path.isfile(path):
            return f"Inject bloccato: file di gioco non trovato ({name}); nessun dato scritto."
        try:
            _probe_writable(path)
        except PermissionError:
            return f"{INJECT_NOT_WRITABLE_ERROR} (file: {name})"
        except OSError as exc:
            return f"Inject bloccato: verifica di scrivibilita' fallita per {name} ({exc})."
    disk = _inject_disk_space(paths[0] if paths else None)
    if disk.get("error"):
        return f"Inject bloccato: {disk['error']}"
    if not disk["sufficient"]:
        return ("Inject bloccato: spazio libero insufficiente sul disco del gioco "
                f"({disk['free_bytes']} byte liberi, ne servono almeno "
                f"{INJECT_MIN_FREE_BYTES} = 2 GiB).")
    return ""


def _ensure_versioned_backup(source):
    """Atomically store a known-good SQPACK file in this project's patch backup."""
    if not os.path.isfile(source):
        return
    version = _game_version()
    safe_version = re.sub(r"[^0-9A-Za-z_.-]+", "_", version or "unknown")
    backup_folder = Path(SQPACK_BACKUP_DIR) / safe_version
    backup_folder.mkdir(parents=True, exist_ok=True)
    backup = backup_folder / (os.path.basename(source) + ".bak")
    version_file = Path(str(backup) + ".version")
    stored = None
    try:
        stored = version_file.read_text(encoding="utf-8").strip()
    except OSError:
        pass
    if backup.exists() and stored == version:
        # A same-build backup is the recovery point from before the first
        # inject. Never replace it merely because the live DAT has since grown
        # or shrunk: the live file may already contain a previous translation.
        # Validate its SQPACK signature and fail closed if the preserved copy
        # is damaged; size differences are expected after EXD injection.
        try:
            with backup.open("rb") as handle:
                magic = handle.read(8)
        except OSError as exc:
            raise OSError(f"Backup SQPACK esistente non leggibile: {backup.name}") from exc
        if magic != b"SqPack\x00\x00":
            raise OSError(f"Backup SQPACK esistente non valido: {backup.name}")
        return
    if backup.exists():
        # Preserve an unrelated or incomplete copy instead of overwriting it.
        safe_old = re.sub(r"[^0-9A-Za-z_.-]+", "_", stored or "legacy-unknown")
        rotated = Path(str(backup) + ".previous-" + safe_old + "-" + str(time.time_ns()))
        os.replace(backup, rotated)
        if version_file.exists():
            os.replace(version_file, Path(str(rotated) + ".version"))
    tmp = version_tmp = None
    try:
        with tempfile.NamedTemporaryFile(dir=backup_folder, prefix=".sqpack-", delete=False) as handle:
            tmp = handle.name
        shutil.copy2(source, tmp)
        if os.path.getsize(tmp) != os.path.getsize(source):
            raise OSError("Copia backup SQPACK incompleta")
        os.replace(tmp, backup)
        tmp = None
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=backup_folder,
                                         prefix=".version-", delete=False) as handle:
            version_tmp = handle.name
            handle.write(version + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(version_tmp, version_file)
        version_tmp = None
    finally:
        for temporary in (tmp, version_tmp):
            if temporary and os.path.exists(temporary):
                os.unlink(temporary)


def _backup_candidates():
    """Prefer a project-local set for this game patch, retaining legacy lookup."""
    version = re.sub(r"[^0-9A-Za-z_.-]+", "_", _game_version() or "unknown")
    folder = Path(SQPACK_BACKUP_DIR) / version
    pattern = r"[0-9a-f]{6}\.win32\.(?:index2?|dat\d+)\.bak"
    if folder.is_dir():
        candidates = [path for path in folder.iterdir()
                      if path.is_file() and re.fullmatch(pattern, path.name, re.IGNORECASE)]
        if candidates:
            return candidates
    try:
        entries = os.listdir(SQPACK_DIR)
    except OSError as exc:
        raise OSError(f"Cartella SQPACK non accessibile: {exc}") from exc
    return [Path(SQPACK_DIR) / filename for filename in entries
            if re.fullmatch(pattern, filename, re.IGNORECASE)]


def _file_sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _normalise_expected_sha256(expected_sha256):
    """Validate {live file name: sha256}; keys may also carry the ".bak" suffix."""
    if not isinstance(expected_sha256, dict) or not expected_sha256:
        raise ValueError("Checksum attesi non validi: serve un dizionario {file: sha256} non vuoto.")
    expected = {}
    for name, digest in expected_sha256.items():
        if not isinstance(name, str) or not isinstance(digest, str):
            raise ValueError("Checksum attesi non validi: nomi e hash devono essere stringhe.")
        key = os.path.basename(name.strip())
        if key.lower().endswith(".bak"):
            key = key[:-4]
        value = digest.strip().lower()
        if not re.fullmatch(r"[0-9a-f]{64}", value):
            raise ValueError(f"Checksum atteso non valido per {key}: servono 64 cifre esadecimali.")
        if key.lower() in {item.lower() for item in expected}:
            raise ValueError(f"Checksum atteso duplicato per {key}.")
        expected[key] = value
    return expected


def restore_sqpack_backups(*, expected_sha256=None):
    """Restore this patch's project backup, falling back to legacy adjacent .bak files.

    With ``expected_sha256`` ({live file name: sha256}) every ``.bak`` is hashed
    before any copy and the restore is refused on a mismatch; after the restore
    the live files are hashed again and must match. Without it the behaviour is
    unchanged.
    """
    expected = None
    if expected_sha256 is not None:
        try:
            expected = _normalise_expected_sha256(expected_sha256)
        except ValueError as exc:
            return {"error": f"Ripristino rifiutato: {exc}"}
    process_error = _inject_process_error()
    if process_error:
        return {"error": process_error.replace("Inject bloccato", "Ripristino bloccato")}
    try:
        backups = _backup_candidates()
    except OSError as exc:
        return {"error": str(exc)}
    pairs = []
    for backup in backups:
        filename = backup.name
        source = Path(SQPACK_DIR) / filename[:-4]
        version_file = Path(str(backup) + ".version")
        try:
            stored = version_file.read_text(encoding="utf-8").strip()
            with backup.open("rb") as handle:
                magic = handle.read(8)
        except OSError as exc:
            return {"error": f"Backup non leggibile o privo della versione: {filename} ({exc})"}
        if stored != _game_version():
            return {"error": f"Backup {filename} appartenente alla patch {stored}, non a {_game_version()}."}
        if magic != b"SqPack\x00\x00":
            return {"error": f"Backup SQPACK non valido: {filename}."}
        pairs.append((source, backup))
    kinds = {"index": False, "index2": False, "dat": False}
    for source, _ in pairs:
        if source.name.endswith(".index"): kinds["index"] = True
        elif source.name.endswith(".index2"): kinds["index2"] = True
        elif re.search(r"\.dat\d+$", source.name): kinds["dat"] = True
    if not all(kinds.values()):
        return {"error": "Set di backup incompleto: servono index, index2 e almeno un DAT."}
    if expected is not None:
        # Every backup must have an expected checksum and match it before any
        # live file is touched; an unknown or extra expectation is refused too.
        by_name = {source.name.lower(): (source, backup) for source, backup in pairs}
        unknown = sorted(name for name in expected if name.lower() not in by_name)
        if unknown:
            return {"error": "Ripristino rifiutato: checksum attesi per file assenti dal set "
                             "di backup: " + ", ".join(unknown) + ". Nessun file di gioco modificato."}
        expected_lower = {name.lower(): value for name, value in expected.items()}
        for source, backup in pairs:
            wanted = expected_lower.get(source.name.lower())
            if wanted is None:
                return {"error": f"Ripristino rifiutato: nessun checksum atteso per il backup "
                                 f"{backup.name}. Nessun file di gioco modificato."}
            try:
                actual = _file_sha256(backup)
            except OSError as exc:
                return {"error": f"Ripristino rifiutato: backup {backup.name} non leggibile "
                                 f"per la verifica SHA-256 ({exc}). Nessun file di gioco modificato."}
            if actual != wanted:
                return {"error": f"Ripristino rifiutato: SHA-256 del backup {backup.name} diverso "
                                 f"da quello atteso (atteso {wanted}, trovato {actual}). "
                                 "Nessun file di gioco modificato."}
    # Restore DATs first; publish their offsets only after the data is in place.
    pairs.sort(key=lambda pair: 1 if pair[0].name.endswith((".index", ".index2")) else 0)
    staged = []
    try:
        for source, backup in pairs:
            source.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=source.parent, prefix=".sqpack-restore-", delete=False) as handle:
                temporary = handle.name
            shutil.copy2(backup, temporary)
            if os.path.getsize(temporary) != backup.stat().st_size:
                raise OSError(f"Copia di ripristino incompleta: {source.name}")
            staged.append((source, temporary))
            if (expected is not None
                    and _file_sha256(temporary) != expected_lower[source.name.lower()]):
                # Nothing has been published yet: the staged copies are discarded.
                raise OSError(f"Copia di ripristino con SHA-256 diverso dall'atteso: {source.name}")
        for source, temporary in staged:
            os.replace(temporary, source)
    except OSError as exc:
        return {"error": f"Ripristino non completato: {exc}"}
    finally:
        for _, temporary in staged:
            if os.path.exists(temporary):
                os.unlink(temporary)
    _invalidate_index_caches()
    if expected is not None:
        mismatched = []
        for source, _ in pairs:
            wanted = expected_lower[source.name.lower()]
            try:
                actual = _file_sha256(source)
            except OSError as exc:
                mismatched.append(f"{source.name} non leggibile ({exc})")
                continue
            if actual != wanted:
                mismatched.append(f"{source.name} (atteso {wanted}, trovato {actual})")
        if mismatched:
            return {"error": "Ripristino eseguito ma verifica post-ripristino fallita: i file "
                             "live non coincidono con i checksum attesi: "
                             + "; ".join(mismatched) + ".",
                    "restored": [source.name for source, _ in pairs],
                    "post_restore_verified": False}
        return {"success": True, "restored": [source.name for source, _ in pairs],
                "game_version": _game_version(), "post_restore_verified": True,
                "verified_sha256": {source.name: expected_lower[source.name.lower()]
                                    for source, _ in pairs}}
    return {"success": True, "restored": [source.name for source, _ in pairs],
            "game_version": _game_version()}


def _index_entry(file_name):
    return _locate_file(file_name)


def _index2_entries(index2_path):
    """Load an index2 hash table once instead of scanning it for every page."""
    cached = _INDEX2_ENTRIES_CACHE.get(index2_path)
    if cached is not None:
        return cached
    entries = {}
    with open(index2_path, "rb") as handle:
        handle.seek(1032)
        table_offset, table_size = struct.unpack("<II", handle.read(8))
        handle.seek(table_offset)
        available = max(0, os.fstat(handle.fileno()).st_size - table_offset)
        table = handle.read(min(table_size, available) // 8 * 8)
        for index, (name_hash, raw) in enumerate(
            struct.iter_unpack("<II", table[:len(table) // 8 * 8])
        ):
            if raw and raw != 0xFFFFFFFF:
                entries[name_hash] = (
                    table_offset + index * 8, (raw & 0x0F) >> 1, (raw & 0xFFFFFFF0) * 8
                )
    _INDEX2_ENTRIES_CACHE[index2_path] = entries
    return entries


def _index2_entry(file_name, index_path=None):
    """Return the matching index2 entry for an EXD path, if present."""
    relative, _, _ = _normalise_game_file(file_name)
    wanted = crc32_lower("exd/" + relative)
    index2_path = (index_path or INDEX_PATH).replace(".index", ".index2")
    try:
        return _index2_entries(index2_path).get(wanted)
    except (OSError, struct.error):
        pass
    return None


class SqpackRollbackError(RuntimeError):
    """The current SQPACK page failed and its best-effort local rollback failed."""


def _inject_one(file_name, raw):
    target = _index_entry(file_name)
    if target is None:
        return {"error": f"{file_name} non trovato nell'indice; nessun dato scritto."}
    index_path, entry_pos, dat_idx, old_offset = target
    target2 = _index2_entry(file_name, index_path)
    if target2 is None:
        return {"error": f"{file_name}: voce index2 assente; inject annullato."}
    if (target2[1], target2[2]) != (dat_idx, old_offset):
        return {"error": f"{file_name}: index e index2 non indicano lo stesso DAT/offset; inject annullato."}
    dat_path = _dat_path(index_path, dat_idx)
    old_size = os.path.getsize(dat_path); new_offset = (old_size + 127) & ~127
    entry = _make_dat_entry(raw)
    valid, detail = _validate_dat_entry(entry, raw)
    if not valid:
        return {"error": f"{file_name}: {detail}"}
    with open(index_path, "rb") as idx:
        idx.seek(entry_pos + 8); old_index_value = idx.read(4)
    old_index2_value = None
    index2_path = index_path.replace(".index", ".index2")
    if target2 is not None:
        with open(index2_path, "rb") as idx2:
            idx2.seek(target2[0] + 4); old_index2_value = idx2.read(4)
    try:
        with open(dat_path, "ab") as dat:
            dat.write(bytes(new_offset - old_size)); dat.write(entry)
        if extract_file(dat_idx, new_offset, index_path) != raw:
            raise ValueError("Verifica di rilettura del nuovo blocco SQPACK fallita.")
        encoded = (new_offset // 8) | (dat_idx << 1)
        with open(index_path, "r+b") as idx:
            idx.seek(entry_pos + 8); idx.write(struct.pack("<I", encoded))
        if target2 is not None:
            with open(index2_path, "r+b") as idx2:
                idx2.seek(target2[0] + 4); idx2.write(struct.pack("<I", encoded))
        _invalidate_index_caches(index_path)
        relocated = _index_entry(file_name)
        if relocated is None or (relocated[2], relocated[3]) != (dat_idx, new_offset):
            raise ValueError("L'indice aggiornato non punta al nuovo blocco.")
        if read_file(file_name) != raw:
            raise ValueError("La pagina riletta dall'indice non corrisponde all'EXD compilato.")
        return {
            "file": file_name,
            "old_offset": hex(old_offset),
            "new_offset": hex(new_offset),
            "_rollback": {
                "index_path": index_path, "entry_pos": entry_pos,
                "old_index_value": old_index_value.hex(),
                "index2_path": index2_path if target2 is not None else None,
                "index2_pos": target2[0] if target2 is not None else None,
                "old_index2_value": old_index2_value.hex() if old_index2_value is not None else None,
                "dat_path": dat_path, "old_size": old_size,
            },
        }
    except Exception as operation_error:
        rollback_errors = []
        try:
            with open(dat_path, "r+b") as dat: dat.truncate(old_size)
        except OSError as exc:
            rollback_errors.append(f"troncamento DAT: {exc}")
        try:
            with open(index_path, "r+b") as idx:
                idx.seek(entry_pos + 8); idx.write(old_index_value)
        except OSError as exc:
            rollback_errors.append(f"ripristino index: {exc}")
        try:
            if target2 is not None and old_index2_value is not None:
                with open(index2_path, "r+b") as idx2:
                    idx2.seek(target2[0] + 4); idx2.write(old_index2_value)
        except OSError as exc:
            rollback_errors.append(f"ripristino index2: {exc}")
        _invalidate_index_caches(index_path)
        if rollback_errors:
            raise SqpackRollbackError(
                f"{operation_error}; rollback della pagina incompleto: " + "; ".join(rollback_errors)
            ) from operation_error
        raise


def _rollback_injection(result):
    rollback = result.get("_rollback") or {}
    try:
        with open(rollback["dat_path"], "r+b") as dat:
            dat.truncate(int(rollback["old_size"]))
        with open(rollback["index_path"], "r+b") as idx:
            idx.seek(int(rollback["entry_pos"]) + 8)
            idx.write(bytes.fromhex(rollback["old_index_value"]))
        if rollback.get("index2_path") and rollback.get("old_index2_value"):
            with open(rollback["index2_path"], "r+b") as idx2:
                idx2.seek(int(rollback["index2_pos"]) + 4)
                idx2.write(bytes.fromhex(rollback["old_index2_value"]))
    finally:
        if rollback.get("index_path"):
            _invalidate_index_caches(rollback["index_path"])


def _canonical_cell_list(cells):
    """Sorted unique ``[row, subrow|None, column]`` list, canonicalized; else None."""
    if not isinstance(cells, list):
        return None
    canonical = []
    for item in cells:
        if (not isinstance(item, list) or len(item) != 3
                or type(item[0]) is not int or item[0] < 0
                or (item[1] is not None and (type(item[1]) is not int or item[1] < 0))
                or type(item[2]) is not int or item[2] < 0):
            return None
        canonical.append((item[0], -1 if item[1] is None else item[1], item[2]))
    if canonical != sorted(set(canonical)):
        return None
    return canonical


def _validate_dependency_certificate(manifest, sheet_name):
    if manifest.get("dependency_certificate_version") != 1:
        return False
    required = manifest.get("required_sheets")
    records = manifest.get("lookup_dependencies")
    cells = manifest.get("translated_cells")
    empty_platform_rows = manifest.get("verified_empty_platform_rows")
    if (not isinstance(required, list)
            or any(not isinstance(item, str)
                   or not re.fullmatch(r"[a-z0-9_]+(?:/[a-z0-9_]+)*", item)
                   for item in required)
            or required != sorted(set(required))
            or not isinstance(records, list)
            or not isinstance(cells, list)
            or not isinstance(empty_platform_rows, list)):
        return False
    canonical_records = []
    for item in records:
        if not isinstance(item, dict):
            return False
        macro = item.get("macro")
        if macro == "SwitchPlatform":
            if set(item) != {"sheet", "macro", "row_id"}:
                return False
            row_id = item["row_id"]
            if row_id is not None and (type(row_id) is not int or row_id < 0):
                return False
        elif macro == "Sheet":
            if set(item) - {"nested"} != {"sheet", "macro", "row_id", "column"}:
                return False
            if any(value is not None and (type(value) is not int or value < 0)
                   for value in (item["row_id"], item["column"])):
                return False
        elif macro == "SheetSub":
            if set(item) - {"nested"} != {"sheet", "macro", "row_id", "column"} \
                    or item["row_id"] is not None or item["column"] is not None:
                return False
        else:
            return False
        # Optional, only ever True (a node inside an integer argument of a Sheet).
        if "nested" in item and item["nested"] is not True:
            return False
        if (not isinstance(item.get("sheet"), str)
                or not re.fullmatch(r"[a-z0-9_]+(?:/[a-z0-9_]+)*", item["sheet"])):
            return False
        canonical_records.append(json.dumps(item, sort_keys=True, separators=(",", ":")))
    if canonical_records != sorted(set(canonical_records)):
        return False
    if sorted({item["sheet"] for item in records}) != required:
        return False
    canonical_cells = _canonical_cell_list(cells)
    if canonical_cells is None:
        return False
    # Optional (manifests compiled before C3 lack it: same as an empty list);
    # identical cells are never also translated cells and exist only for
    # Variant 1 sheets (subrow None).
    identical_cells = _canonical_cell_list(manifest.get("verified_identical_cells", []))
    if (identical_cells is None or set(identical_cells) & set(canonical_cells)
            or any(cell[1] != -1 for cell in identical_cells)):
        return False
    if (sheet_name != "platform"
            and empty_platform_rows):
        return False
    if (any(type(item) is not int or item < 0 for item in empty_platform_rows)
            or empty_platform_rows != sorted(set(empty_platform_rows))):
        return False
    return True


def _manifest_reviewed_identities(manifest):
    """Bilingual-reviewed identities compiled in Italian (empty if none)."""
    review = manifest.get("tag_review")
    reviewed = review.get("compiled_identities") if isinstance(review, dict) else None
    return reviewed if isinstance(reviewed, list) else []


def _partial_overlay_certified(manifest):
    """True when a manifest consented to a partial FR overlay at compile time."""
    return (manifest.get("overlay_mode") == "incremental"
            and isinstance(manifest.get("localized_tag_skips"), list)
            and _validate_coverage_certificate(manifest))


def _compiled_sheet_manifest_if_live(sheet_name, *, allow_partial=False):
    """Return a validated manifest only if its exact FR output is in SQPACK.

    By default the manifest must have zero localized-tag skips. With
    ``allow_partial`` an incremental manifest with a valid coverage
    certificate is accepted too: per-cell lookup checks downstream still
    require the referenced cell in ``translated_cells``.
    """
    manifest_path = os.path.join(EXD_DIR, f"{sheet_name}.manifest.json")
    try:
        with open(manifest_path, encoding="utf-8") as handle:
            manifest = json.load(handle)
        skips_accepted = (manifest.get("localized_tag_skips") == []
                          or (allow_partial and _partial_overlay_certified(manifest)))
        if (manifest.get("format") != 2 or manifest.get("sheet") != sheet_name
                or manifest.get("target_language") != "fr"
                or manifest.get("game_version") != _game_version()
                or not isinstance(manifest.get("required_sheets"), list)
                or not skips_accepted
                or not _validate_dependency_certificate(manifest, sheet_name)):
            return None
        # The certificate also validates same-sheet lookups. They do not
        # prevent verifying the installed bytes of the sheet itself.
        exh = read_file(f"{sheet_name}.exh")
        if not exh or manifest.get("schema_sha256") != hashlib.sha256(exh).hexdigest():
            return None
        schema = parse_exh(exh)
        pages = _page_files(sheet_name, schema, "fr")
        expected_files = {entry[2] for entry in pages}
        if not expected_files or set(manifest.get("files", [])) != expected_files:
            return None
        output_hashes = manifest.get("output_sha256")
        if not isinstance(output_hashes, dict) or set(output_hashes) != expected_files:
            return None
        if not all(
            isinstance(output_hashes.get(file_name), str)
            and hashlib.sha256(raw).hexdigest() == output_hashes[file_name]
            for _, _, file_name, raw in pages
        ):
            return None
        return manifest
    except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
        return None


def _compiled_sheet_output_is_live(sheet_name):
    return _compiled_sheet_manifest_if_live(sheet_name) is not None


def _manifest_fixed_columns(manifest, name, file_name, schema):
    """Selector columns a manifest declares for one page, re-checked on the allowlist."""
    import italian_attributive_overlay as overlay

    block = manifest.get("italian_attributive")
    if block is None:
        return {}
    cells = block.get("fixed_cells", {}).get(file_name, []) if isinstance(block, dict) else None
    if not isinstance(cells, list):
        raise ValueError("Blocco italian_attributive del manifest non valido")
    fixed_columns = {}
    for item in cells:
        if (not isinstance(item, list) or len(item) != 3 or type(item[0]) is not int
                or (item[1] is not None and type(item[1]) is not int) or type(item[2]) is not int):
            raise ValueError("Cella fissa italian_attributive non valida")
        key = overlay._row_key(item[0], item[1] if schema["variant"] == 2 else "")
        if item[2] not in overlay.allowed_fixed_columns(name, key):
            raise ValueError(f"Colonna fissa {item[2]} fuori allowlist ({name} {key})")
        fixed_columns.setdefault((item[0], item[1]), set()).add(item[2])
    return fixed_columns


def _prepare_inject_sqpack(exh_name, *, allow_partial_overlay=False):
    """Validate every input and generated block without writing game files.

    ``allow_partial_overlay`` is the second, inject-time consent to a partial
    FR overlay; the first is a manifest compiled with
    ``overlay_mode="incremental"`` and a valid coverage certificate.
    """
    _require_partial_flag(allow_partial_overlay)
    name = exh_name.lower().replace(".exh", "")
    manifest_path = os.path.join(EXD_DIR, f"{name}.manifest.json")
    if not os.path.exists(manifest_path):
        return {"error": "Manifest compilazione assente. Estrarre e compilare nuovamente il foglio."}
    with open(manifest_path, encoding="utf-8") as handle:
        manifest = json.load(handle)
    if manifest.get("format") != 2 or manifest.get("sheet") != name:
        return {"error": "Manifest obsoleto o riferito a un altro foglio. Ricompilare prima dell'inject."}
    target_language = str(manifest.get("target_language", "en")).lower()
    if target_language not in ("en", "fr"):
        return {"error": "Lingua di destinazione non supportata nel manifest. Ricompilare il foglio."}
    if manifest.get("game_version") != _game_version():
        return {"error": "Il gioco è stato aggiornato dopo la compilazione. Estrarre e ricompilare il foglio."}
    review_provenance = manifest.get("tag_review")
    if (target_language == "fr" and isinstance(review_provenance, dict)
            and review_provenance.get("store") == ".fr-tag-reviews"):
        try:
            verify_compilation_inputs(name, manifest)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            return {"error": f"Revisione bilingue o workspace cambiata dopo la compilazione: {exc}"}
    if target_language == "fr":
        tag_skips = manifest.get("localized_tag_skips")
        if not isinstance(tag_skips, list):
            return {"error": "Manifest FR senza certificazione dei tag localizzati. Ricompilare prima dell'inject."}
        if tag_skips and not allow_partial_overlay:
            return {"error": (
                f"Overlay FR parziale: {len(tag_skips)} celle/tag non sono stati trasformati in italiano. "
                "Nessun inject eseguito; completare la revisione tag e ricompilare."
            )}
        if tag_skips and manifest.get("overlay_mode") != "incremental":
            return {"error": (
                f"Overlay FR parziale ({len(tag_skips)} celle/tag) in un manifest non compilato in "
                "modalità incrementale: inject parziale rifiutato. Ricompilare con "
                "overlay_mode=\"incremental\" per consentirlo."
            )}
        if tag_skips and not _validate_coverage_certificate(manifest):
            return {"error": (
                "Manifest FR incrementale senza certificato di copertura valido. "
                "Ricompilare il foglio prima del preflight/inject parziale."
            )}
    if target_language == "fr" and not _validate_dependency_certificate(manifest, name):
        return {"error": (
            "Manifest FR senza certificazione valida delle dipendenze e celle tradotte. "
            "Ricompilare il foglio prima del preflight/inject."
        )}
    italian_attributive = manifest.get("italian_attributive")
    # Italian Attributive groups count as Italian content for that sheet only.
    italian_attributive_cells = (name == "attributive" and isinstance(italian_attributive, dict)
                                 and type(italian_attributive.get("attributive_cells")) is int
                                 and italian_attributive["attributive_cells"] > 0)
    if (target_language == "fr" and allow_partial_overlay
            and not manifest.get("translated_cells")
            and not _manifest_reviewed_identities(manifest)
            and not italian_attributive_cells):
        return {"error": "Nessuna cella italiana nel manifest: inject inutile."}
    required_sheets = manifest.get("required_sheets", [])
    current_exh = read_file(f"{name}.exh")
    if not current_exh or manifest.get("schema_sha256") != hashlib.sha256(current_exh).hexdigest():
        return {"error": "Schema EXH cambiato dopo la compilazione. Estrarre e ricompilare il foglio."}
    schema = parse_exh(current_exh)
    originals = {file_name: original for _, _, file_name, original
                 in _page_files(name, schema, target_language)}
    files = manifest.get("files", [])
    if not files:
        return {"error": "Manifest senza file EXD."}
    if set(files) != set(originals):
        return {"error": "Le pagine EXD della patch non corrispondono al manifest. Ricompilare il foglio."}
    if target_language == "fr" and any(not str(file_name).endswith("_fr.exd") for file_name in files):
        # A language-neutral page (<sheet>_<n>.exd) is shared by every client
        # language: overlaying it changes EN/JA/DE text too (e.g. world names).
        return {"error": ("Sheet senza pagine per lingua: l'overlay FR cambierebbe il testo di "
                          "tutte le lingue. Inject rifiutato."),
                "reason_code": "language_neutral_page"}
    results = []
    byte_audit = []
    for file_name in files:
        path = os.path.join(EXD_DIR, file_name)
        if not os.path.isfile(path):
            return {"error": f"File compilato mancante: {file_name}. Nessun inject eseguito."}
        target = _index_entry(file_name)
        if target is None:
            return {"error": f"{file_name} non trovato nell'indice. Nessun inject eseguito."}
        target2 = _index2_entry(file_name, target[0])
        if target2 is None:
            return {"error": f"{file_name}: voce index2 assente. Nessun inject eseguito."}
        if (target[2], target[3]) != (target2[1], target2[2]):
            return {"error": f"{file_name}: index e index2 non coincidono. Nessun inject eseguito."}
        original = originals.get(file_name)
        if manifest.get("source_sha256", {}).get(file_name) != hashlib.sha256(original).hexdigest():
            return {"error": f"{file_name}: sorgente SQPACK cambiata dopo la compilazione. Ricompilare."}
        with open(path, "rb") as compiled_file:
            raw = compiled_file.read()
        if manifest.get("output_sha256", {}).get(file_name) != hashlib.sha256(raw).hexdigest():
            return {"error": f"{file_name}: checksum dell'EXD compilato non valido."}
        try:
            _row_records(raw, schema)
        except (ValueError, struct.error) as exc:
            return {"error": f"{file_name}: EXD compilato non valido ({exc})."}
        try:
            _verify_compiled_page_structure(original, raw, schema,
                                            _manifest_fixed_columns(manifest, name, file_name, schema))
        except (CompiledPageStructureError, ValueError) as exc:
            return {"error": f"{file_name}: {exc}. Nessun inject eseguito."}
        valid, detail = _validate_dat_entry(_make_dat_entry(raw), raw)
        if not valid:
            return {"error": f"{file_name}: preflight SQPACK fallito ({detail})."}
        results.append((file_name, raw))
        delta = len(raw) - len(original)
        byte_audit.append({
            "file": file_name,
            "original_bytes": len(original),
            "translated_bytes": len(raw),
            "delta_bytes": delta,
            "changed": delta != 0,
            "warning": (f"Dimensione EXD variata di {delta:+d} byte: possibile rischio di crash."
                        if delta else "")
        })
    return {
        "success": True, "name": name, "schema": schema,
        "target_language": target_language,
        "required_sheets": required_sheets if target_language == "fr" else [],
        "lookup_dependencies": manifest.get("lookup_dependencies", []),
        "translated_cells": manifest.get("translated_cells", []),
        "verified_empty_platform_rows": manifest.get("verified_empty_platform_rows", []),
        "verified_identical_cells": manifest.get("verified_identical_cells", []),
        "originals": originals, "prepared": results,
        "byte_audit": byte_audit,
        "overlay_mode": manifest.get("overlay_mode", "strict"),
        "coverage": manifest.get("coverage"),
        "skipped_cells": (len(manifest.get("localized_tag_skips"))
                          if isinstance(manifest.get("localized_tag_skips"), list) else 0),
        "skip_reason_counts": manifest.get("skip_reason_counts", {}),
        "deferred_dependencies": manifest.get("deferred_dependencies", []),
    }


def _require_partial_flag(allow_partial_overlay):
    """The inject-time consent must be a real bool: no truthy stand-ins."""
    if type(allow_partial_overlay) is not bool:
        raise TypeError("allow_partial_overlay deve essere True o False (bool).")
    return allow_partial_overlay


def _partial_kwargs(allow_partial_overlay):
    # Default calls keep their historic shape (tests patch these helpers
    # with single-argument callables); the flag is passed only when set.
    return {"allow_partial_overlay": True} if _require_partial_flag(allow_partial_overlay) else {}


def _require_mixed_flag(allow_mixed_lookups, allow_partial_overlay):
    """Third consent (mixed IT/FR text through lookups): a real bool, and only
    on top of ``allow_partial_overlay=True``."""
    if type(allow_mixed_lookups) is not bool:
        raise TypeError("allow_mixed_lookups deve essere True o False (bool).")
    if allow_mixed_lookups and allow_partial_overlay is not True:
        raise ValueError(
            "allow_mixed_lookups richiede allow_partial_overlay=True: il testo misto nelle "
            "lookup è ammesso solo insieme al consenso all'overlay FR parziale.")
    return allow_mixed_lookups


def _mixed_kwargs(allow_mixed_lookups):
    # As _partial_kwargs: forwarded only when granted, so default calls keep
    # their historic shape.
    return {"allow_mixed_lookups": True} if allow_mixed_lookups is True else {}


# Pseudo-sheets without an EXH: the client decodes the RowID and reads a real
# sheet. Used only with allow_mixed_lookups, where a lookup to them is a
# dynamic mixed lookup towards the listed sheets (never a satisfied lookup).
# - objstr: index = RowID // 1_000_000 per Dalamud SheetRedirectResolver, as
#   replicated in tag_review/french_noun_reference.py (indices 8-9 empty).
# - actstr: PARTIAL list. The repository has no verified ActStr redirect
#   table (only ObjStr is replicated); these are the sheets named by the
#   04/10 diagnosis, other families are not listed until verified.
# Informational only (report of the batch/live/absent state): gates nothing.
PSEUDO_SHEETS = {
    "objstr": ("bnpcname", "enpcresident", "treasure", "aetheryte", "gatheringpointname",
               "eobjname", "mount", "companion", "item"),
    "actstr": ("action", "craftaction", "generalaction", "trait"),
}


def _coverage_summary(prepared):
    return {key: prepared.get(key) for key in (
        "overlay_mode", "coverage", "skipped_cells", "skip_reason_counts",
        "deferred_dependencies")}


def _lookup_summary(closure, allow_mixed_lookups):
    """Result fields for the lookup closure.

    ``satisfied_no_text`` (nested C1 lookups) is present only when not empty,
    in every mode, so a default result without such lookups keeps its
    historic shape; ``mixed_lookups`` is present (possibly empty) only with
    ``allow_mixed_lookups``.
    """
    summary = {}
    if closure["satisfied_no_text"]:
        summary["satisfied_no_text"] = closure["satisfied_no_text"]
    if allow_mixed_lookups:
        summary["mixed_lookups"] = closure["mixed_lookups"]
    return summary


def preflight_inject_sqpack(exh_name, *, allow_partial_overlay=False, allow_mixed_lookups=False):
    """Public read-only inject validation for tests and patch audits."""
    _require_partial_flag(allow_partial_overlay)
    _require_mixed_flag(allow_mixed_lookups, allow_partial_overlay)
    prepared = _prepare_inject_sqpack(exh_name, **_partial_kwargs(allow_partial_overlay))
    if "error" in prepared:
        return prepared
    closure = _lookup_dependency_closure(
        [prepared], **_partial_kwargs(allow_partial_overlay),
        **_mixed_kwargs(allow_mixed_lookups))
    lookup_failures = closure["failures"]
    if lookup_failures:
        return {"error": (
            "Lookup non verificati nel client: "
            + "; ".join(lookup_failures)
            + ". Includere questi fogli nello stesso batch d'inject oppure applicare "
              "prima il loro EXD compilato e ripetere il preflight."
        )}
    result = {
        "success": True,
        "sheet": prepared["name"],
        "pages": len(prepared["prepared"]),
        "game_version": _game_version(),
        "required_sheets": prepared.get("required_sheets", []),
        "byte_audit": prepared["byte_audit"],
        "changed_pages": sum(item["changed"] for item in prepared["byte_audit"]),
    }
    if allow_partial_overlay:
        result.update(_coverage_summary(prepared))
    result.update(_lookup_summary(closure, allow_mixed_lookups))
    return result


def _target_schema(target_name, cache):
    """Parsed game EXH of a lookup target (cached), or None when not provable."""
    if target_name not in cache:
        schema = None
        try:
            raw = read_file(f"{target_name}.exh")
            if raw:
                parsed = parse_exh(raw)
                columns = parsed["columns"]
                if (isinstance(columns, list) and columns
                        and all(isinstance(column, (list, tuple)) and len(column) == 2
                                and type(column[0]) is int for column in columns)):
                    schema = parsed
        except (OSError, ValueError, TypeError, KeyError, IndexError, struct.error):
            schema = None
        cache[target_name] = schema
    return cache[target_name]


def _target_columns(target_name, cache):
    """EXH columns of a lookup target (cached), or None when not provable."""
    schema = _target_schema(target_name, cache)
    return schema["columns"] if schema is not None else None


def _lookup_reads_no_text(dependency, columns):
    """The lookup cannot read text from a target with these EXH columns.

    A ``Sheet`` lookup naming a literal column is text-free when that column
    exists and is not a string; any other ``Sheet``/``SheetSub`` lookup only
    when the target has no string column at all. ``SwitchPlatform`` always
    reads Platform text. This alone is not C1: see ``_lookup_dependency_closure``
    (only a ``nested`` node, an integer index, is satisfied by it).
    """
    if not columns or dependency.get("macro") not in ("Sheet", "SheetSub"):
        return False
    column = dependency.get("column")
    if dependency["macro"] == "Sheet" and type(column) is int:
        return 0 <= column < len(columns) and columns[column][0] != 0
    return all(typ != 0 for typ, _ in columns)


def _string_cell(pages, schema, row_id, column):
    """Raw bytes of string cell (row_id, subrow None, column) in ``pages``."""
    for _, raw in pages:
        for record in _row_records(raw, schema):
            if record["row_id"] == row_id and record["subs"]:
                sub = record["subs"][0]
                if sub["sub_id"] is not None:
                    return None
                return _raw_string(raw, record, sub["fixed"], schema["columns"], column)
    return None


def _baseline_fr_cell(sheet_name, row_id, column, cache):
    """FR source bytes of a Variant 1 cell from the verified EN/FR baseline."""
    if sheet_name not in cache:
        baseline_root, entries, _ = _current_source_baseline()
        stem = f"fr/{sheet_name}_original_fr"
        rows = csv.reader(io.StringIO(
            _verified_baseline_artifact(baseline_root, entries, f"{stem}.csv").decode("utf-8"),
            newline=""))
        tags = json.loads(_verified_baseline_artifact(baseline_root, entries,
                                                      f"{stem}_tags.json").decode("utf-8"))
        next(rows, None)
        cache[sheet_name] = ({int(row[0]): row for row in rows if row}, tags)
    rows, tags = cache[sheet_name]
    row = rows.get(row_id)
    if row is None or 1 + column >= len(row):
        return None
    return bytes(compile_sestring(row[1 + column], tags))


def _residual_untranslated_cells(target):
    """True unless the coverage certificate proves no untranslated FR text.

    ``untranslated_it - en_equals_fr`` counts cells left in French whose EN
    and FR differ; identical/empty cells (EN = FR) are not French residue.
    """
    coverage = target.get("coverage")
    if not isinstance(coverage, dict):
        return True
    untranslated, equal = coverage.get("untranslated_it"), coverage.get("en_equals_fr")
    if type(untranslated) is not int or type(equal) is not int:
        return True
    return untranslated - equal > 0


def _lookup_dependency_closure(prepared_sheets, *, allow_partial_overlay=False,
                               allow_mixed_lookups=False):
    """Per-cell lookup closure; blocking in both overlay modes.

    Historic rules (unchanged by default): ``allow_partial_overlay`` only lets
    an already-live incremental target sheet be considered; a lookup without
    a per-cell check (``SheetSub``, or ``Sheet`` with a dynamic row/column)
    is refused when its target, live or in the batch, still has skipped
    cells; ``SwitchPlatform`` needs a translated or verified-empty row.

    Proven-safe cases accepted without any new consent:
    - C1: a ``nested`` lookup (inside the row/column argument of another
      ``Sheet``: an integer index) whose target provably has no text there
      (``_lookup_reads_no_text`` on the game EXH): ``satisfied_no_text``.
      A lookup rendered in the text is never C1: the client may redirect it
      to a text sheet (SheetRedirectResolver), so it stays an error.
    - C3: ``Sheet(row,col)`` towards a cell in the manifest's
      ``verified_identical_cells`` (IT = EN = FR plain text), re-verified
      here against the compiled/live, FR source and EN bytes; a declared
      cell that does not verify is a named error.

    ``allow_mixed_lookups`` (only with ``allow_partial_overlay``) records in
    ``mixed_lookups`` instead of failing: a dynamic lookup towards a target
    with skipped cells (``dynamic_partial_target``) or with French residue
    (``dynamic_untranslated_cells``), a literal ``Sheet(row,col)`` towards
    an untranslated cell (``untranslated_cell``), a text lookup towards a
    target without text there (``client_redirect``, real sheet unknown: no
    verified redirect table in the repository) and the ``PSEUDO_SHEETS``
    (``pseudo_sheet``, with the batch/live/absent state of each real sheet).
    A target neither included nor live stays an error.
    Each live target is validated (and its pages hashed) once per call.
    """
    _require_partial_flag(allow_partial_overlay)
    _require_mixed_flag(allow_mixed_lookups, allow_partial_overlay)
    selected = {sheet["name"]: sheet for sheet in prepared_sheets}
    failures = set()
    mixed = {}
    no_text = {}
    live_targets = {}
    schemas = {}
    page_cache = {}
    baseline_cache = {}
    identical_checks = {}

    def live_target(target_name):
        if target_name not in live_targets:
            live_targets[target_name] = (
                _compiled_sheet_manifest_if_live(target_name, allow_partial=True)
                if allow_partial_overlay else _compiled_sheet_manifest_if_live(target_name))
        return live_targets[target_name]

    def batch_target(target_name):
        target = selected.get(target_name)
        return target if target is not None and target.get("target_language") == "fr" else None

    def entry(owner, dependency, **extra):
        item = {"owner": owner["name"], "target": dependency["sheet"],
                "macro": dependency["macro"], "row_id": dependency.get("row_id"),
                "column": dependency.get("column"), **extra}
        return json.dumps(item, sort_keys=True, ensure_ascii=False), item

    def text_free(dependency):
        return _lookup_reads_no_text(dependency, _target_columns(dependency["sheet"], schemas))

    def nested_no_text(owner, dependency):
        """C1, evaluated only where the lookup would otherwise not pass."""
        if dependency.get("nested") is True and text_free(dependency):
            key, item = entry(owner, dependency)
            no_text[key] = item
            return True
        return False

    def mixed_lookup(owner, dependency, reason, **extra):
        if not allow_mixed_lookups:
            return False
        key, item = entry(owner, dependency, reason=reason, **extra)
        mixed[key] = item
        return True

    def pages(target_name, schema, language):
        key = (target_name, language)
        if key not in page_cache:
            page_cache[key] = [(file_name, raw) for _, _, file_name, raw
                               in _page_files(target_name, schema, language)]
        return page_cache[key]

    def identical_problem(target_name, target, row_id, column):
        """None when a declared identical cell verifies now, else the reason."""
        key = (target_name, row_id, column)
        if key in identical_checks:
            return identical_checks[key]
        problem = None
        try:
            schema = _target_schema(target_name, schemas)
            if schema is None:
                problem = "EXH non leggibile"
            elif schema.get("variant") != 1:
                problem = "sheet Variant 2"
            elif not 0 <= column < len(schema["columns"]) or schema["columns"][column][0] != 0:
                problem = "colonna non di testo"
            else:
                in_batch = batch_target(target_name) is target
                compiled_pages = (list(target.get("prepared") or []) if in_batch
                                  else pages(target_name, schema, "fr"))
                compiled = _string_cell(compiled_pages, schema, row_id, column)
                if in_batch:
                    originals = target.get("originals") or {}
                    source = _string_cell(list(originals.items()), schema, row_id, column)
                else:
                    source = _baseline_fr_cell(target_name, row_id, column, baseline_cache)
                english = _string_cell(pages(target_name, schema, "en"), schema, row_id, column)
                if compiled is None:
                    problem = "riga assente"
                elif compiled in (b"", b"\x00") or b"\x02" in compiled:
                    problem = "cella vuota o con macro SeString"
                elif source != compiled:
                    problem = "byte compilati diversi dalla sorgente FR"
                elif english != compiled:
                    problem = "byte EN diversi"
        except (OSError, ValueError, TypeError, KeyError, IndexError, struct.error) as exc:
            problem = f"verifica non riuscita ({type(exc).__name__})"
        identical_checks[key] = problem
        return problem

    for owner in prepared_sheets:
        records = owner.get("lookup_dependencies", [])
        record_sheets = {item.get("sheet") for item in records if isinstance(item, dict)}
        if record_sheets != set(owner.get("required_sheets", [])):
            failures.add(f"{owner['name']}: certificato lookup incompleto")
            continue
        for dependency in records:
            target_name = dependency["sheet"]
            target = batch_target(target_name)
            if target is None:
                target = live_target(target_name)
            if target is None:
                if nested_no_text(owner, dependency):
                    continue
                if (dependency["macro"] != "SwitchPlatform" and dependency.get("nested") is not True
                        and target_name not in PSEUDO_SHEETS and text_free(dependency)
                        and mixed_lookup(owner, dependency, "client_redirect",
                                         redirect_sheet="unknown")):
                    continue
                if (target_name in PSEUDO_SHEETS and dependency["macro"] != "SwitchPlatform"
                        and allow_mixed_lookups):
                    states = []
                    for real in PSEUDO_SHEETS[target_name]:
                        state = ("batch" if batch_target(real) is not None
                                 else "live" if live_target(real) is not None else "absent")
                        states.append({"sheet": real, "state": state})
                    mixed_lookup(owner, dependency, "pseudo_sheet", resolved_sheets=states)
                    continue
                failures.add(
                    f"{target_name} (richiesto da {owner['name']}, non incluso né già applicato)"
                )
                continue

            translated_cells = target.get("translated_cells", [])
            if dependency["macro"] == "SwitchPlatform":
                row_id = dependency.get("row_id")
                translated_rows = {cell[0] for cell in translated_cells}
                empty_rows = set(target.get("verified_empty_platform_rows", []))
                if (type(row_id) is not int
                        or (row_id not in translated_rows and row_id not in empty_rows)):
                    failures.add(
                        f"Platform#{row_id if row_id is not None else '?'} "
                        f"(richiesto da {owner['name']}, testo non tradotto o vuoto non verificato)"
                    )
            elif (dependency["macro"] == "Sheet"
                  and type(dependency.get("row_id")) is int
                  and type(dependency.get("column")) is int):
                row_id, column = dependency["row_id"], dependency["column"]
                if any(cell[0] == row_id and cell[2] == column for cell in translated_cells):
                    continue
                if any(cell[0] == row_id and cell[1] is None and cell[2] == column
                       for cell in target.get("verified_identical_cells") or []):
                    problem = identical_problem(target_name, target, row_id, column)
                    if problem is None:
                        continue
                    failures.add(
                        f"{target_name}#{row_id}.Col_{column} (richiesto da {owner['name']}, "
                        f"cella identica dichiarata ma non verificata: {problem})"
                    )
                    continue
                if (not nested_no_text(owner, dependency)
                        and not mixed_lookup(owner, dependency, "untranslated_cell")):
                    failures.add(
                        f"{target_name}#{row_id}.Col_{column} "
                        f"(richiesto da {owner['name']}, cella non tradotta)"
                    )
            elif allow_partial_overlay and (target.get("skipped_cells")
                                            or target.get("localized_tag_skips")):
                if (not nested_no_text(owner, dependency)
                        and not mixed_lookup(owner, dependency, "dynamic_partial_target")):
                    failures.add(
                        f"{target_name} (richiesto da {owner['name']}, lookup {dependency['macro']} "
                        "dinamica verso un foglio con celle non convertite)"
                    )
            elif allow_mixed_lookups and _residual_untranslated_cells(target):
                # Without the consent this case passes as before Fase A.
                mixed_lookup(owner, dependency, "dynamic_untranslated_cells")
    return {"failures": sorted(failures),
            "mixed_lookups": [mixed[key] for key in sorted(mixed)],
            "satisfied_no_text": [no_text[key] for key in sorted(no_text)]}


def _lookup_dependency_failures(prepared_sheets, *, allow_partial_overlay=False,
                                allow_mixed_lookups=False):
    """Blocking lookup failures only (see ``_lookup_dependency_closure``)."""
    return _lookup_dependency_closure(
        prepared_sheets, allow_partial_overlay=allow_partial_overlay,
        allow_mixed_lookups=allow_mixed_lookups)["failures"]


def preflight_inject_sqpack_batch(exh_names, *, allow_partial_overlay=False,
                                  allow_mixed_lookups=False):
    """Read-only preflight for a multi-sheet injection, including lookups.

    ``allow_mixed_lookups`` (only with ``allow_partial_overlay``) accepts the
    lookups listed in the result's ``mixed_lookups`` instead of failing.
    """
    _require_partial_flag(allow_partial_overlay)
    _require_mixed_flag(allow_mixed_lookups, allow_partial_overlay)
    names = []
    for value in exh_names:
        name = str(value).strip().lower().replace("\\", "/").strip("/")
        if name.endswith(".exh"):
            name = name[:-4]
        if not re.fullmatch(r"[a-z0-9_]+(?:/[a-z0-9_]+)*", name):
            return {"success": False, "results": [],
                    "error": f"Nome EXH non valido: {value}"}
        if name not in names:
            names.append(name)
    if not names:
        return {"success": False, "results": [], "error": "Nessun EXH selezionato."}

    prepared_sheets = []
    results = []
    for name in names:
        try:
            prepared = _prepare_inject_sqpack(name, **_partial_kwargs(allow_partial_overlay))
        except Exception as exc:
            prepared = {"error": str(exc)}
        if "error" in prepared:
            return {"success": False,
                    "results": [{"sheet": item["name"], "success": False,
                                 "skipped": True,
                                 "error": "Preflight batch non completato."}
                                for item in prepared_sheets]
                    + [{"sheet": name, "success": False,
                        "error": str(prepared["error"])}]
                    + [{"sheet": later, "success": False, "skipped": True,
                        "error": "Preflight batch non completato."}
                       for later in names[len(prepared_sheets) + 1:]]}
        prepared_sheets.append(prepared)

    closure = _lookup_dependency_closure(
        prepared_sheets, **_partial_kwargs(allow_partial_overlay),
        **_mixed_kwargs(allow_mixed_lookups))
    lookup_failures = closure["failures"]
    if lookup_failures:
        message = ("Lookup dipendenti non verificati: "
                   + "; ".join(lookup_failures) + ".")
        return {"success": False, "results": [
            {"sheet": item["name"], "success": False, "error": message}
            for item in prepared_sheets]}

    flattened = [(sheet["name"], file_name)
                 for sheet in prepared_sheets
                 for file_name, _ in sheet["prepared"]]
    if len([file_name for _, file_name in flattened]) != len(
            {file_name for _, file_name in flattened}):
        return {"success": False, "results": [
            {"sheet": name, "success": False,
             "error": "Collisione: due EXH includono la stessa pagina EXD."}
            for name in names]}

    for sheet in prepared_sheets:
        audits = sheet["byte_audit"]
        entry = {"sheet": sheet["name"], "success": True,
                 "pages": len(sheet["prepared"]),
                 "target_language": sheet["target_language"],
                 "required_sheets": sheet.get("required_sheets", []),
                 "byte_audit": audits,
                 "changed_pages": sum(item["changed"] for item in audits)}
        if allow_partial_overlay:
            entry.update(_coverage_summary(sheet))
        results.append(entry)
    # Read-only: free space only; the write probe runs at inject time.
    disk = _inject_disk_space()
    return {"success": True, "results": results,
            "total_pages": sum(item["pages"] for item in results),
            "inject_precheck": {"disk": disk, "disk_space_ok": disk["sufficient"],
                                "writable_probe": WRITABLE_PROBE_NOT_RUN},
            **_lookup_summary(closure, allow_mixed_lookups)}


def hard_inject_sqpack_batch(exh_names, progress_callback=None, *, allow_partial_overlay=False,
                             allow_mixed_lookups=False):
    """Preflight and inject a set of sheets as one rollback-capable operation."""
    _require_partial_flag(allow_partial_overlay)
    _require_mixed_flag(allow_mixed_lookups, allow_partial_overlay)

    def report(**progress):
        if progress_callback is not None:
            try:
                progress_callback(progress)
            except Exception:
                # Observability must never interrupt preflight, backup or rollback.
                pass

    names = []
    for value in exh_names:
        name = str(value).strip().lower().replace("\\", "/").strip("/")
        if name.endswith(".exh"):
            name = name[:-4]
        if not re.fullmatch(r"[a-z0-9_]+(?:/[a-z0-9_]+)*", name):
            return {"success": False, "total": 0, "results": [],
                    "error": f"Nome EXH non valido: {value}"}
        if name not in names:
            names.append(name)
    if not names:
        return {"success": False, "total": 0, "results": [], "error": "Nessun EXH selezionato."}

    process_error = _inject_process_error()
    if process_error:
        return {"success": False, "total": len(names), "results": [
            {"name": name, "success": False, "error": process_error} for name in names]}

    prepared_sheets = []
    for position, name in enumerate(names):
        report(phase='Preflight SQPACK', current_name=name, completed=position,
               total=len(names), unit='fogli', percent=5 + int(position * 60 / len(names)))
        try:
            prepared = _prepare_inject_sqpack(name, **_partial_kwargs(allow_partial_overlay))
        except Exception as exc:
            prepared = {"error": str(exc)}
        if "error" in prepared:
            failure = f"Preflight {name} fallito: {prepared['error']}"
            results = [{"name": name, "success": False, "error": failure}]
            results.extend({"name": later, "success": False, "skipped": True,
                            "error": "Nessun inject eseguito: preflight del batch non completato."}
                           for later in names[position + 1:])
            results[:0] = [{"name": earlier["name"], "success": False, "skipped": True,
                            "error": "Nessun inject eseguito: preflight del batch non completato."}
                           for earlier in prepared_sheets]
            return {"success": False, "total": len(names), "results": results}
        prepared_sheets.append(prepared)
        report(phase='Preflight SQPACK', current_name=name, completed=position + 1,
               total=len(names), unit='fogli', percent=5 + int((position + 1) * 60 / len(names)))

    closure = _lookup_dependency_closure(
        prepared_sheets, **_partial_kwargs(allow_partial_overlay),
        **_mixed_kwargs(allow_mixed_lookups))
    lookup_failures = closure["failures"]
    if lookup_failures:
        message = (
            "Lookup dipendenti non verificati: "
            + "; ".join(lookup_failures)
            + ". Nessun inject eseguito; selezionare i fogli dipendenti nello stesso batch."
        )
        return {"success": False, "total": len(names), "results": [
            {"name": name, "success": False, "error": message} for name in names]}

    for sheet in prepared_sheets:
        if len(sheet["prepared"]) != len(sheet["byte_audit"]):
            return {"success": False, "total": len(names), "results": [
                {"name": name, "success": False,
                 "error": "Preflight non coerente: numero di pagine e audit byte diverso."}
                for name in names]}
    flattened = [(sheet["name"], file_name, raw, audit)
                 for sheet in prepared_sheets
                 for (file_name, raw), audit in zip(sheet["prepared"], sheet["byte_audit"])]
    file_names = [item[1] for item in flattened]
    if len(file_names) != len(set(file_names)):
        return {"success": False, "total": len(names), "results": [
            {"name": name, "success": False, "error": "Collisione: due EXH includono la stessa pagina EXD."}
            for name in names]}

    # Back up every DAT and index touched before any SQPACK write.
    backup_sources = []
    for _, file_name, _, _ in flattened:
        target = _index_entry(file_name)
        if target is None:
            return {"success": False, "total": len(names), "results": [
                {"name": name, "success": False,
                 "error": f"Preflight batch non piu' valido: {file_name} non trovato nell'indice."}
                for name in names]}
        index_path, _, dat_idx, _ = target
        backup_sources.extend((index_path, index_path.replace(".index", ".index2"),
                               _dat_path(index_path, dat_idx)))
    unique_backup_sources = list(dict.fromkeys(backup_sources))
    # Elevation/permission probe and free space, before the first backup or write.
    precheck_error = _inject_precheck(unique_backup_sources)
    if precheck_error:
        return {"success": False, "total": len(names), "results": [
            {"name": name, "success": False, "error": precheck_error} for name in names]}
    report(phase='Backup preventivo SQPACK', current_name=None, completed=0,
           total=len(unique_backup_sources), unit='file di backup', percent=66)
    try:
        for position, source in enumerate(unique_backup_sources):
            report(phase='Backup preventivo SQPACK', current_name=Path(source).name,
                   completed=position, total=len(unique_backup_sources),
                   unit='file di backup',
                   percent=66 + int(position * 14 / max(1, len(unique_backup_sources))))
            _ensure_versioned_backup(source)
    except (OSError, ValueError) as exc:
        return {"success": False, "total": len(names), "results": [
            {"name": name, "success": False, "error": f"Backup preventivo non completato: {exc}"}
            for name in names]}

    # Recheck immediately before the first write; game launch during preflight must abort.
    process_error = _inject_process_error()
    if process_error:
        return {"success": False, "total": len(names), "results": [
            {"name": name, "success": False, "error": process_error} for name in names]}

    injected = []
    try:
        for position, (sheet_name, file_name, raw, _) in enumerate(flattened):
            report(phase='Scrittura SQPACK', current_name=f'{sheet_name} · {file_name}',
                   completed=position, total=len(flattened),
                   unit='pagine EXD', percent=80 + int(position * 20 / max(1, len(flattened))))
            result = _inject_one(file_name, raw)
            if "error" in result:
                raise RuntimeError(result["error"])
            injected.append(result)
            report(phase='Scrittura SQPACK', current_name=f'{sheet_name} · {file_name}',
                   completed=position + 1, total=len(flattened),
                   unit='pagine EXD', percent=80 + int((position + 1) * 20 / max(1, len(flattened))))
    except Exception as exc:
        rollback_errors = []
        if isinstance(exc, SqpackRollbackError):
            rollback_errors.append(str(exc))
        for result in reversed(injected):
            try:
                _rollback_injection(result)
            except Exception as rollback_exc:
                rollback_errors.append(str(rollback_exc))
        if rollback_errors:
            detail = f"Inject interrotto; ERRORE CRITICO: rollback incompleto: {exc}. " + "; ".join(rollback_errors)
        else:
            detail = f"Inject annullato; rollback dell'intero batch eseguito: {exc}"
        return {"success": False, "total": len(names), "results": [
            {"name": name, "success": False, "rolled_back": not rollback_errors,
             "error": detail} for name in names]}

    cursor = 0
    results = []
    for sheet in prepared_sheets:
        count = len(sheet["prepared"])
        injected_sheet = injected[cursor:cursor + count]
        audit = sheet["byte_audit"]
        public_files = [{key: value for key, value in item.items() if key != "_rollback"}
                        for item in injected_sheet]
        entry = {"name": sheet["name"], "success": True, "files": public_files,
                 "pages": count, "byte_audit": audit,
                 "changed_pages": sum(item["changed"] for item in audit)}
        if allow_partial_overlay:
            entry.update(_coverage_summary(sheet))
        results.append(entry)
        cursor += count
    return {"success": True, "total": len(results), "results": results,
            **_lookup_summary(closure, allow_mixed_lookups)}


def hard_inject_sqpack(exh_name, *, allow_partial_overlay=False, allow_mixed_lookups=False):
    """Compatibility wrapper for one-sheet callers; all writes use batch safety."""
    _require_partial_flag(allow_partial_overlay)
    _require_mixed_flag(allow_mixed_lookups, allow_partial_overlay)
    batch = hard_inject_sqpack_batch([exh_name], **_partial_kwargs(allow_partial_overlay),
                                     **_mixed_kwargs(allow_mixed_lookups))
    if not batch.get("success"):
        errors = [item.get("error") for item in batch.get("results", []) if item.get("error")]
        return {"error": errors[0] if errors else batch.get("error", "Inject non completato.")}
    result = batch["results"][0]
    for key in ("satisfied_no_text", "mixed_lookups"):
        if key in batch:
            result = {**result, key: batch[key]}
    return result

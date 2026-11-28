"""Restore the original SQPACK archives from a verified R1111 backup."""
import argparse
import json
import re
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

from install_verified_candidate import check_closed, digest, replace_archive


def restore(backup):
    check_closed()
    manifest = json.loads((backup / "restore.json").read_text(encoding="utf8"))
    live = Path(manifest["sqpack"]).resolve(strict=True)
    version = live.parents[1] / "ffxivgame.ver"
    if version.read_text().strip() != manifest["build"]:
        raise RuntimeError("Il client è stato aggiornato dopo l'installazione")
    before, after = manifest["before"], manifest["after"]
    if before.keys() != after.keys():
        raise RuntimeError("Inventario di ripristino incompleto")
    for name in before:
        if not re.fullmatch(r"(?:000000|060000|0a0000)\.win32\.(?:dat[0-7]|index2?)", name):
            raise RuntimeError(f"Archivio inatteso: {name}")
        if digest(backup / name) != before[name] or digest(live / name) != after[name]:
            raise RuntimeError(f"Archivio o backup diverso dal manifest: {name}")
    with TemporaryDirectory(prefix="r1111-restore-", dir=live.parent) as workspace:
        stage = Path(workspace)
        installed = stage / "installed"
        installed.mkdir()
        for name in before:
            shutil.copy2(backup / name, stage / name)
            shutil.copy2(live / name, installed / name)
            if digest(stage / name) != before[name] or digest(installed / name) != after[name]:
                raise RuntimeError(f"Copia di ripristino incoerente: {name}")
        restored = []
        try:
            for name in before:
                check_closed()
                if version.read_text().strip() != manifest["build"] or digest(live / name) != after[name]:
                    raise RuntimeError(f"Archivio modificato durante il ripristino: {name}")
                replace_archive(stage / name, live / name)
                restored.append(name)
            if any(digest(live / name) != before[name] for name in restored):
                raise RuntimeError("Verifica finale del ripristino fallita")
        except BaseException:
            for name in reversed(restored):
                replace_archive(installed / name, live / name)
            raise
    return len(restored)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("backup", type=Path)
    print(f"Archivi ripristinati e verificati: {restore(parser.parse_args().backup)}")

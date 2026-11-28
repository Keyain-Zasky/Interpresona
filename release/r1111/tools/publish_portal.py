"""Publish the verified R1111 Windows bundle alongside legacy downloads."""
import hashlib
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import urlopen


ROOT = Path("/opt/ffxiv-portal")
EXPECTED_MAIN = "24dabd0af5f1c4e012cea40fcec17dd0c82daf0db8b98f815e6e161d9244df39"
PACKAGE_SHA256 = "d82baf53ca0b14c363601f2e1ae5d7da12a92add8c79466f506a0ba408ebac86"
PACKAGE = "Interpresona-R1111-Windows.zip"
DOWNLOAD = "/api/v1/download/installer/windows-r1111"
CARD = """<section class="download-intro"><p class="eyebrow">PRIMA RELEASE PUBBLICA R1111</p>
<h1>Interpresona per Windows</h1><p>Traduzione italiana per FFXIV <code>2026.11.03.0000.0000</code>.
L’archivio include testi, correzioni grafiche, immagini inglesi e ripristino.
Richiede Python 3.11 o successivo. Estrai lo ZIP e segui il file README;
poi seleziona <strong>Français</strong> nel launcher.</p>
<p><a class="button primary" href="/api/v1/download/installer/windows-r1111">Scarica R1111 per Windows</a></p>
<p class="muted">Le app qui sotto appartengono alle release precedenti.
R1111 è stata verificata con l’installer Windows dedicato.</p></section>"""


def digest(path):
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def replace_once(code, old, new):
    if code.count(old) != 1:
        raise RuntimeError(f"Portal source differs at {old!r}")
    return code.replace(old, new, 1)


def restart():
    subprocess.run(["systemctl", "restart", "ffxiv-portal"], check=True, timeout=30)


def verify():
    url = "http://127.0.0.1:8000"
    for _ in range(15):
        try:
            with urlopen(url + "/healthz", timeout=3) as health:
                if health.status == 200:
                    break
        except OSError:
            time.sleep(1)
    else:
        raise RuntimeError("Portal health check failed")
    with urlopen(url + "/installer", timeout=10) as page:
        if b"Scarica R1111 per Windows" not in page.read():
            raise RuntimeError("R1111 download card missing")
    with urlopen(url + DOWNLOAD, timeout=30) as response:
        if hashlib.file_digest(response, "sha256").hexdigest() != PACKAGE_SHA256:
            raise RuntimeError("Published zip does not match the verified package")


def publish(source):
    main = ROOT / "main.py"
    package = ROOT / "data" / "installers" / PACKAGE
    if digest(main) != EXPECTED_MAIN or digest(source) != PACKAGE_SHA256 or package.exists():
        raise RuntimeError("Unexpected portal source, package or existing deployment")
    original = main.read_text(encoding="utf-8")
    code = replace_once(original, 'INSTALLER_PLATFORMS = {',
                        'INSTALLER_PLATFORMS = {\n    "windows-r1111": "' + PACKAGE + '",')
    code = replace_once(code, 'version = str(versions.get(platform_name) or INSTALLER_VERSION)',
                        'version = "R1111" if platform_name == "windows-r1111" else str(versions.get(platform_name) or INSTALLER_VERSION)')
    current = '    return public_shell("Scarica l’app", downloads(available_installer_packages(), INSTALLER_PACKAGE.is_file()))'
    new = ("    packages = available_installer_packages()\n"
           f"    headline = {CARD!r} if \"windows-r1111\" in packages else ''\n"
           '    return public_shell("Scarica l’app", headline + downloads(packages, INSTALLER_PACKAGE.is_file()))')
    code = replace_once(code, current, new)
    compile(code, str(main), "exec")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    backup = ROOT / "backups" / f"r1111-publication-{stamp}"
    backup.mkdir(mode=0o700, parents=True)
    shutil.copy2(main, backup / "main.py")
    staged_code = backup / "main.new.py"
    staged_package = package.with_suffix(".zip.new")
    staged_code.write_text(code, encoding="utf-8")
    shutil.copystat(main, staged_code)
    os.chown(staged_code, main.stat().st_uid, main.stat().st_gid)
    shutil.copyfile(source, staged_package)
    staged_package.chmod(0o644)
    if digest(staged_package) != PACKAGE_SHA256 or digest(main) != EXPECTED_MAIN:
        raise RuntimeError("Portal or package changed during staging")
    try:
        os.replace(staged_package, package)
        os.replace(staged_code, main)
        restart()
        verify()
    except BaseException:
        shutil.copy2(backup / "main.py", staged_code)
        original_stat = (backup / "main.py").stat()
        os.chown(staged_code, original_stat.st_uid, original_stat.st_gid)
        os.replace(staged_code, main)
        package.unlink(missing_ok=True)
        restart()
        raise
    print(f"Published {DOWNLOAD}; backup: {backup}")


if __name__ == "__main__":
    publish(Path(sys.argv[1]))

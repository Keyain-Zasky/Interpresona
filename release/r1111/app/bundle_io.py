"""Exception-safe replacement of an already validated, flat CSV bundle."""
import os
import json
from pathlib import Path
import secrets
import shutil
from contextlib import contextmanager


def _directory_owner(directory):
    meta = os.stat(directory)
    return meta.st_uid, meta.st_gid


def make_owned_dir(path):
    """mkdir that never leaves a root-owned directory in a translator tree.

    A directory created by root (CT121 review broker/service) gets the owner and
    group of its parent; an existing directory is never changed. POSIX only for
    the ownership; elsewhere a plain ``mkdir(exist_ok=True)``.
    """
    path = Path(path)
    try:
        path.mkdir()
    except FileExistsError:
        return path
    if hasattr(os, 'geteuid') and os.geteuid() == 0:
        uid, gid = _directory_owner(path.parent)
        # lchown: if the entry were swapped for a symlink, only the link changes.
        os.chown(path, uid, gid, follow_symlinks=False)
    return path


def open_owned_lock(path):
    """Open (creating if missing) a persistent lock file as a binary 'a+b' stream.

    Owner decision 11/10/2026 (root-owned state/write-locks/*.lock blocked the
    translator): no symlink is followed (O_NOFOLLOW); a file *created* here gets
    mode 0644 and, when the caller is root, the owner and group of its
    directory. An existing lock — possibly held by another process — is opened
    as it is and never chowned or chmodded.
    """
    path = Path(path)
    nofollow = getattr(os, 'O_NOFOLLOW', None)
    if nofollow is None:  # Windows Studio: no ownership model to preserve
        return path.open('a+b')
    flags = (os.O_RDWR | os.O_APPEND | nofollow | getattr(os, 'O_CLOEXEC', 0)
             | getattr(os, 'O_BINARY', 0))
    created = False
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        try:
            fd = os.open(path, flags | os.O_CREAT | os.O_EXCL, 0o644)
            created = True
        except FileExistsError:  # created concurrently: use it as it is
            fd = os.open(path, flags)
    try:
        if created:
            if hasattr(os, 'fchmod'):
                os.fchmod(fd, 0o644)  # independent of the umask, like the other locks
            if hasattr(os, 'geteuid') and os.geteuid() == 0:
                uid, gid = _directory_owner(path.parent)
                os.fchown(fd, uid, gid)
        return os.fdopen(fd, 'a+b')
    except BaseException:
        os.close(fd)
        raise


# CT121 (POSIX): shared by concurrent agents, so wait. Studio (Windows): an
# import/compile reports a busy workspace at once, as before.
LOCK_WAIT_SECONDS = 0.0 if os.name == 'nt' else 120.0


def _wait_for_lock(try_lock, errors, wait):
    """Retry a non-blocking kernel lock with backoff until ``wait`` seconds pass.

    Several writers (tag-review service, Antigravity instances, broker) share
    the workspace lock and each holds it only for a short save; failing at the
    first conflict made concurrent agents reject each other's work. Waiting a
    bounded time serialises them instead; a writer stuck longer still fails.
    """
    import time
    deadline = time.monotonic() + max(0.0, wait)
    delay = 0.05
    while True:
        try:
            try_lock()
            return
        except errors as exc:
            if time.monotonic() >= deadline:
                raise OSError('Un altro import sta scrivendo in questa cartella') from exc
            time.sleep(delay)
            delay = min(delay*2, 1.0)


@contextmanager
def directory_lock(directory, wait=None):
    """Persistent lock file; only the kernel lock denotes a running writer."""
    wait = LOCK_WAIT_SECONDS if wait is None else wait
    with open_owned_lock(Path(directory)/'.bundle-write.lock') as handle:
        if os.name == 'nt':
            import msvcrt
            if os.fstat(handle.fileno()).st_size == 0:
                handle.write(b'0')
                handle.flush()
            handle.seek(0)
            _wait_for_lock(lambda: msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1),
                           OSError, wait)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            _wait_for_lock(lambda: fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB),
                           BlockingIOError, wait)
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)


def _make_staging_dir(directory):
    """Create a unique staging directory that inherits the destination ACL.

    ``tempfile.mkdtemp`` requests mode 0o700. Since Python 3.12.4 on Windows
    that mode installs a protected DACL (SYSTEM, Administrators, OWNER RIGHTS
    only); files created inside inherit it and ``os.replace`` keeps it, so the
    installed bundle members end up unreadable to the interactive user when the
    writer ran elevated. Creating the directory with the default mode keeps the
    normal inheritance from ``directory``. POSIX keeps the private 0o700 mode.
    """
    directory = Path(directory)
    for _ in range(64):
        candidate = directory / f'.bundle-{secrets.token_hex(8)}'
        try:
            if os.name == 'nt':
                os.mkdir(candidate)
            else:
                os.mkdir(candidate, 0o700)
        except FileExistsError:
            continue
        return candidate
    raise OSError('Impossibile creare la cartella di staging del bundle')


def replace_bundle(directory, files):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    with directory_lock(directory):
        return _replace_locked(directory, files)


def _replace_locked(directory, files):
    pending = next(directory.glob('.bundle-*/recovery.json'), None)
    if pending is not None:
        raise OSError(f'Import precedente da verificare prima di continuare. Recovery: {pending.parent}')
    changed = {}
    for name, data in files.items():
        if Path(name).name != name or name in ('.', '..'):
            raise ValueError('Invalid bundle member')
        target = directory/name
        if target.is_symlink():
            raise ValueError('Bundle destination must not be a symlink')
        if not target.is_file() or target.read_bytes() != data:
            changed[name] = data
    if not changed:
        return
    staging = _make_staging_dir(directory)
    committed = []
    keep_recovery = False
    try:
        (staging/'recovery.json').write_text(json.dumps({
            'destination': str(directory.resolve()),
            'members': {str(i): name for i, name in enumerate(changed)}}, indent=2))
        for i, (name, data) in enumerate(changed.items()):
            target = directory/name
            if target.exists():
                shutil.copy2(target, staging/f'{i}.old')
            with (staging/f'{i}.new').open('wb') as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            if target.exists():
                shutil.copymode(target, staging/f'{i}.new')
        try:
            for i, name in enumerate(changed):
                os.replace(staging/f'{i}.new', directory/name)
                committed.append((i, name))
        except BaseException:
            failures = []
            for i, name in reversed(committed):
                try:
                    old = staging/f'{i}.old'
                    if old.exists():
                        os.replace(old, directory/name)
                    else:
                        (directory/name).unlink()
                except OSError as error:
                    failures.append(str(error))
            if failures:
                keep_recovery = True
                raise OSError(f'Import rollback incomplete. Recovery files: {staging}; {failures}')
            raise
    finally:
        if not keep_recovery:
            shutil.rmtree(staging)

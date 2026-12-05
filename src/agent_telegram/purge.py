"""Check or remove an unshared standalone state directory."""

from __future__ import annotations

import argparse
import json
import os
import stat
from contextlib import ExitStack, contextmanager
from pathlib import Path

from agent_telegram.codex_watch import single_instance_lock
from agent_telegram.settings import PACKAGE_ROOT, _local_appdata, jobs_dir, var_dir
from agent_telegram.tgbridge.config import log_dir

# tgbridge.config creates "tgbridge" for config/state and "logs" by default.
# CodexSource submits to jobs_dir() and codex_app_client.open_session writes its pipe cache.
STATE_DIRS = frozenset({"tgbridge", "logs"})
STATE_FILES = frozenset({"codex-app-pipe.json"})


def _ordinary(info: os.stat_result, path: Path) -> None:
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError(f"State path contains a link or reparse point: {path}")


def _directory(path: Path, expected: os.stat_result | None = None) -> os.stat_result:
    info = path.lstat()
    _ordinary(info, path)
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError(f"Expected a state directory at {path}.")
    if expected is not None and not os.path.samestat(info, expected):
        raise ValueError(f"State path changed during purge: {path}")
    return info


@contextmanager
def _pinned_directory(path: Path, expected: os.stat_result | None = None):
    info = _directory(path, expected)
    if os.name != "nt":
        yield info
        return

    import pywintypes
    import win32con
    import win32file

    # Omit FILE_SHARE_DELETE so a checked directory cannot be replaced while
    # scanning or deleting its children. Open the directory itself, never its link target.
    try:
        handle = win32file.CreateFile(
            str(path), 0, win32con.FILE_SHARE_READ | win32con.FILE_SHARE_WRITE, None,
            win32con.OPEN_EXISTING, win32file.FILE_FLAG_BACKUP_SEMANTICS | win32file.FILE_FLAG_OPEN_REPARSE_POINT, None,
        )
    except pywintypes.error as error:
        raise OSError(str(error)) from error
    try:
        _directory(path, info)
        yield info
    finally:
        handle.Close()


def _check_contents(path: Path, directories: set[str]) -> dict[str, os.stat_result]:
    approved = {}
    unexpected = []
    has_bridge = False
    with os.scandir(path) as entries:
        for entry in entries:
            child = Path(entry.path)
            # Windows DirEntry.stat does not supply the file identity for the snapshot.
            info = child.lstat()
            _ordinary(info, child)
            if entry.name in directories and stat.S_ISDIR(info.st_mode):
                has_bridge |= entry.name == "tgbridge"
                approved[entry.name] = info
            elif entry.name in STATE_FILES and stat.S_ISREG(info.st_mode):
                approved[entry.name] = info
            elif len(unexpected) < 5:
                unexpected.append(repr(entry.name))
    if unexpected:
        raise ValueError(f"Unexpected entries in the state directory: {', '.join(unexpected)}")
    if not has_bridge:
        raise ValueError("The state directory has no tgbridge subdirectory.")
    return approved


def _verify(path: Path, info: os.stat_result) -> tuple[Path, dict[str, os.stat_result], Path]:
    resolved = path.resolve(strict=True)
    local = _local_appdata()
    override = os.environ.get("AGENT_TG_VAR_DIR")
    roots = (local / "agent-telegram",) + ((Path(override),) if override else ())
    if resolved == Path(resolved.anchor) or not any(resolved.is_relative_to(root.resolve()) for root in roots):
        raise ValueError(f"State path is a filesystem root or is outside the state roots: {resolved}")
    for protected in (local, Path.home(), PACKAGE_ROOT):
        canonical = protected.resolve()
        if canonical.is_relative_to(resolved):
            raise ValueError(f"Purge would remove a protected directory: {protected}")
        for ancestor in (canonical, *canonical.parents):
            try:
                same = os.path.samestat(info, ancestor.stat())
            except FileNotFoundError:
                continue
            if same:
                raise ValueError(f"Purge would remove a protected directory: {protected}")
    configured_logs = Path(os.path.abspath(log_dir()))
    resolved_logs = configured_logs.resolve()
    if resolved_logs == resolved:
        raise ValueError("The bridge log directory is the state directory. "
                         "Unset TGBRIDGE_LOG_DIR or delete the directory by hand.")
    directories = set(STATE_DIRS) | {jobs_dir().name}
    if resolved_logs.is_relative_to(resolved):
        relative_logs = resolved_logs.relative_to(resolved)
        directories.add(relative_logs.parts[0])
        configured_logs = path / relative_logs
    return resolved, _check_contents(path, directories), configured_logs


def _same_entry(path: Path, expected: os.stat_result) -> os.stat_result:
    info = path.lstat()
    _ordinary(info, path)
    if stat.S_IFMT(info.st_mode) != stat.S_IFMT(expected.st_mode) or not os.path.samestat(info, expected):
        raise ValueError(f"State path changed during purge: {path}")
    return info


def _walk(path: Path, expected: os.stat_result, *, delete: bool,
          approved: dict[str, os.stat_result] | None = None, keep: Path | None = None) -> None:
    with _pinned_directory(path, expected):
        with os.scandir(path) as entries:
            for entry in entries:
                child = Path(entry.path)
                info = entry.stat(follow_symlinks=False)
                _ordinary(info, child)
                if approved is not None:
                    if entry.name not in approved:
                        raise ValueError(f"Unexpected entry appeared in the state directory: {child}")
                    info = _same_entry(child, approved[entry.name])
                if child == keep:
                    continue
                if stat.S_ISDIR(info.st_mode):
                    child_info = info if approved is not None else _directory(child)
                    _walk(child, child_info, delete=delete, keep=keep)
                elif delete:
                    if approved is not None:
                        _same_entry(child, info)
                    else:
                        _ordinary(child.lstat(), child)
                    child.unlink()
    if delete and (keep is None or not keep.is_relative_to(path)):
        _directory(path, expected)
        path.rmdir()


def _delete(path: Path, info: os.stat_result, approved: dict[str, os.stat_result], logs: Path) -> None:
    lock_path = logs / "bridge.lock"
    keep = lock_path if lock_path.is_relative_to(path) else None

    retained = {}
    with ExitStack() as lock_parents:
        for directory in reversed(lock_path.parents):
            if directory == Path(directory.anchor):
                _directory(directory)
                continue
            expected = info if directory == path else None
            if directory.parent == path:
                expected = approved.get(directory.name)
                if expected is None:
                    # The bridge creates its log directory on startup. Reserve it
                    # explicitly if the lock is the first file that will use it.
                    directory.mkdir()
                    expected = _directory(directory)
                    approved[directory.name] = expected
            elif directory != path:
                directory.mkdir(exist_ok=True)
            current = lock_parents.enter_context(_pinned_directory(directory, expected))
            if keep is not None and directory.is_relative_to(path):
                retained[directory] = current
        try:
            existing_lock = lock_path.lstat()
        except FileNotFoundError:
            existing_lock = None
        if existing_lock is not None:
            _ordinary(existing_lock, lock_path)
            if not stat.S_ISREG(existing_lock.st_mode):
                raise ValueError(f"The bridge lock is not a regular file: {lock_path}")
        lock = single_instance_lock(lock_path)
        if lock is None:
            raise ValueError("The bridge is running. Stop it before purging state.")
        with lock:
            lock_info = lock_path.lstat()
            _ordinary(lock_info, lock_path)
            _walk(path, info, delete=True, approved=approved, keep=keep)

    if keep is None:
        # The external lock guarded deletion, but is outside the confirmed tree.
        return
    # The only survivors should be the lock and the directories that contain it.
    for directory, child in zip(retained, (*list(retained)[1:], lock_path)):
        _directory(directory, retained[directory])
        with os.scandir(directory) as entries:
            if {entry.name for entry in entries} != {child.name}:
                raise ValueError(f"Contents changed during purge: {directory}")
    _same_entry(lock_path, lock_info)
    lock_path.unlink()
    for directory in reversed(retained):
        _directory(directory, retained[directory])
        directory.rmdir()


def purge(expect: str | None = None) -> Path:
    path = Path(os.path.abspath(var_dir()))
    if path == Path(path.anchor) or path.drive.startswith(("\\\\?\\", "\\\\.\\")):
        raise ValueError(f"State path is a filesystem root or device path: {path}")
    with ExitStack() as parents:
        for parent in reversed(path.parents):
            if parent == Path(parent.anchor):
                _directory(parent)
            else:
                parents.enter_context(_pinned_directory(parent))
        with _pinned_directory(path) as info:
            resolved, approved, logs = _verify(path, info)
            if expect is not None and str(resolved) != expect:
                raise ValueError(f"State path changed during purge: {resolved}")
            # Verify the complete tree before the first removal.
            _walk(path, info, delete=False)
        if expect is not None:
            try:
                _delete(path, info, approved, logs)
            except (OSError, ValueError) as error:
                raise ValueError(f"Deletion stopped. Remaining entries are under {resolved}. {error}") from error
        return resolved


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("check").add_argument("--running", help=argparse.SUPPRESS)
    commands.add_parser("delete").add_argument("--expect", required=True)
    try:
        args = parser.parse_args(argv)
        if args.action == "check" and args.running:
            raise ValueError(f"The bridge is still responding at {args.running}.")
        path = purge(args.expect if args.action == "delete" else None)
    except (OSError, ValueError, RuntimeError) as error:
        print(json.dumps({"error": str(error)}))
        return 1
    print(json.dumps({"path": str(path)}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

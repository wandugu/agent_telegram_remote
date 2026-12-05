"""Standard-library-only helpers for publishing files atomically and lightweight file checks."""

from __future__ import annotations

import os
from pathlib import Path
import time
from typing import Any

_REPLACE_TIMEOUT_S = 2.0
_INITIAL_DELAY_S = 0.01
_MAX_DELAY_S = 0.2


def sqlite_change_fingerprint(db: str | os.PathLike[str]) -> tuple[Any, ...] | None:
    """Return a short-lived read-only fingerprint of a SQLite database and its WAL/SHM sidecars.

    Opens no persistent handles so external apps (e.g. Codex Desktop, Antigravity)
    can freely checkpoint, migrate, or replace their database files on Windows.
    Returns ``None`` if the database is missing, unreadable, or the ``-shm`` WAL
    index header is mid-update (callers should fail open and query SQLite directly).
    """
    db_path = Path(db)
    try:
        st = os.stat(db_path)
        with open(db_path, "rb") as stream:
            head = stream.read(28)
    except OSError:
        return None
    if len(head) < 28:
        return None
    db_sig = (st.st_ino, st.st_size, st.st_mtime_ns, head[24:28])

    wal_path = db_path.with_name(db_path.name + "-wal")
    wal_sig: tuple[int, int, int, bytes] | None = None
    try:
        wst = os.stat(wal_path)
        with open(wal_path, "rb") as stream:
            whead = stream.read(32)
        wal_sig = (wst.st_ino, wst.st_size, wst.st_mtime_ns, whead)
    except FileNotFoundError:
        wal_sig = None
    except OSError:
        return None

    shm_path = db_path.with_name(db_path.name + "-shm")
    shm_sig: bytes | None = None
    try:
        with open(shm_path, "rb") as stream:
            shead = stream.read(96)
    except FileNotFoundError:
        shm_sig = None
    except OSError:
        return None
    else:
        if len(shead) < 96 or shead[:48] != shead[48:96] or not any(shead[:48]):
            # WAL-index header is uninitialized or currently being rewritten; fail open.
            return None
        shm_sig = shead[:48]

    return (db_sig, wal_sig, shm_sig)


def replace_atomic(
    source: str | bytes | os.PathLike[str] | os.PathLike[bytes],
    destination: str | bytes | os.PathLike[str] | os.PathLike[bytes],
) -> None:
    """Replace a file, retrying only Windows access/sharing violations for 2 s.

    Pass paths through unchanged, including any Windows verbatim-path prefix.
    The caller owns temporary-file cleanup. On failure the last exception is
    re-raised unchanged; other platforms call ``os.replace`` exactly once.
    """
    if os.name != "nt":
        return os.replace(source, destination)

    deadline = None
    delay = _INITIAL_DELAY_S
    while True:
        try:
            return os.replace(source, destination)
        except OSError as exc:
            if getattr(exc, "winerror", None) not in (5, 32):
                raise
            now = time.monotonic()
            if deadline is None:
                deadline = now + _REPLACE_TIMEOUT_S
            remaining = deadline - now
            if remaining <= 0:
                raise
            time.sleep(min(delay, remaining))
            delay = min(delay * 2, _MAX_DELAY_S)

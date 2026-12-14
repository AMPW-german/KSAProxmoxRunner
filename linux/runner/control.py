"""Durable control-directory state and cross-platform advisory file locks."""

from __future__ import annotations

import json
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

if os.name == "posix":
    import fcntl
else:
    fcntl = None
    import msvcrt


class LockBusy(RuntimeError):
    pass


class FileLock:
    def __init__(self, path: Path, *, blocking: bool = False) -> None:
        self.path = path
        self.blocking = blocking
        self._file = None

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        f = open(self.path, "a+b")
        try:
            if os.name == "posix":
                assert fcntl is not None
                try:
                    fcntl.flock(f.fileno(), fcntl.LOCK_EX | (0 if self.blocking else fcntl.LOCK_NB))
                except BlockingIOError as exc:
                    raise LockBusy("lock is held") from exc
            else:
                f.seek(0, os.SEEK_END)
                if f.tell() == 0:
                    f.write(b"\0")
                    f.flush()
                f.seek(0)
                try:
                    mode = msvcrt.LK_LOCK if self.blocking else msvcrt.LK_NBLCK
                    msvcrt.locking(f.fileno(), mode, 1)
                except OSError as exc:
                    raise LockBusy("lock is held") from exc
            self._file = f
        except Exception:
            f.close()
            raise

    def release(self) -> None:
        if self._file is None:
            return
        f = self._file
        self._file = None
        if os.name == "posix":
            assert fcntl is not None
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        else:
            f.seek(0)
            try:
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
        f.close()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()


def fsync_directory(path: Path) -> None:
    if os.name != "posix":
        return
    dir_fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def atomic_write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(value, f, sort_keys=True, separators=(",", ":"))
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
        fsync_directory(path.parent)
    except Exception:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
        raise


_MISSING = object()


def read_json(path: Path, default: Any = _MISSING) -> Any:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        if default is _MISSING:
            raise
        return default


class ControlStore:
    """State guarded by one short-held blocking control lock.

    state.json atomically carries queued, active, blocked, and last_result
    together. Invalid JSON or a non-object state fails closed by raising.
    """

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.state_path = self.root / "state.json"
        self.service_lock_path = self.root / "service.lock"
        self.control_lock_path = self.root / "control.lock"

    @contextmanager
    def locked(self) -> Iterator[None]:
        with FileLock(self.control_lock_path, blocking=True):
            yield

    def read_state(self) -> dict:
        try:
            value = read_json(self.state_path)
        except FileNotFoundError:
            value = {}
        if not isinstance(value, dict):
            raise ValueError("control state is not a JSON object")
        for key in ("queued", "active", "blocked", "last_result"):
            item = value.get(key)
            if item is not None and not isinstance(item, dict):
                raise ValueError(f"control state field {key} is invalid")
        value.setdefault("queued", None)
        value.setdefault("active", None)
        value.setdefault("blocked", None)
        value.setdefault("last_result", None)
        return value

    def write_state(self, state: dict) -> None:
        atomic_write_json(self.state_path, state)

import hashlib
import json
import os
import re
import sys
import tempfile
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Self

from retranslator.constants import RUNNER_SLUG_HASH_LENGTH, RUNNER_SLUG_MAX_LENGTH

_SLUG_SEPARATORS = re.compile(r"[^a-z0-9]+")


def book_slug(book_path: Path | str) -> str:
    stem = Path(book_path).stem
    normalized = unicodedata.normalize("NFKD", stem).encode("ascii", "ignore").decode("ascii")
    cleaned = _SLUG_SEPARATORS.sub("-", normalized.lower()).strip("-")
    needs_hash = (
        not cleaned
        or not stem.isascii()
        or len(stem) > RUNNER_SLUG_MAX_LENGTH
        or len(cleaned) > RUNNER_SLUG_MAX_LENGTH
    )
    if not needs_hash:
        return cleaned
    digest = hashlib.sha256(stem.encode("utf-8")).hexdigest()[:RUNNER_SLUG_HASH_LENGTH]
    max_prefix = RUNNER_SLUG_MAX_LENGTH - RUNNER_SLUG_HASH_LENGTH - 1
    prefix = cleaned[:max_prefix].rstrip("-") if cleaned else "book"
    return f"{prefix}-{digest}"


def service_name_for_book(book_path: Path | str) -> str:
    return f"retranslator-{book_slug(book_path)}"


@dataclass(frozen=True, slots=True)
class RunnerStatus:
    pid: int
    service_name: str
    chapter_num: int | None
    stage: str
    started_at: str
    updated_at: str

    def to_dict(self) -> dict[str, object]:
        return {
            "pid": self.pid,
            "service_name": self.service_name,
            "chapter_num": self.chapter_num,
            "stage": self.stage,
            "started_at": self.started_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> "RunnerStatus":
        pid = data["pid"]
        service_name = data["service_name"]
        chapter_num = data["chapter_num"]
        stage = data["stage"]
        started_at = data["started_at"]
        updated_at = data["updated_at"]
        if isinstance(pid, bool) or not isinstance(pid, int):
            raise TypeError("pid must be an integer")
        if not isinstance(service_name, str):
            raise TypeError("service_name must be a string")
        if chapter_num is not None and (
            isinstance(chapter_num, bool) or not isinstance(chapter_num, int)
        ):
            raise TypeError("chapter_num must be an integer or null")
        if not isinstance(stage, str) or not isinstance(started_at, str):
            raise TypeError("stage and started_at must be strings")
        if not isinstance(updated_at, str):
            raise TypeError("updated_at must be a string")
        return cls(
            pid=pid,
            service_name=service_name,
            chapter_num=chapter_num,
            stage=stage,
            started_at=started_at,
            updated_at=updated_at,
        )


def atomic_write_bytes(path: Path, data: bytes) -> None:
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, raw_temp = tempfile.mkstemp(
        prefix=f".{destination.name}.", suffix=".tmp", dir=destination.parent
    )
    temp_path = Path(raw_temp)
    open_fd: int | None = fd
    try:
        stream = os.fdopen(fd, "wb")
        open_fd = None
        with stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_path, destination)
    except BaseException:
        if open_fd is not None:
            os.close(open_fd)
        temp_path.unlink(missing_ok=True)
        raise


def write_runner_status(path: Path, status: RunnerStatus) -> None:
    payload = json.dumps(status.to_dict(), ensure_ascii=False).encode("utf-8")
    atomic_write_bytes(path, payload)


def read_runner_status(path: Path) -> RunnerStatus | None:
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    try:
        return RunnerStatus.from_dict(data)
    except (KeyError, TypeError, ValueError):
        return None


class RunnerLockError(RuntimeError):
    def __init__(self, lock_path: Path, active_status: RunnerStatus | None) -> None:
        self.lock_path = lock_path
        self.active_status = active_status
        if active_status is None:
            message = f"Runner lock is already held: {lock_path}"
        else:
            message = (
                f"Runner lock is already held by pid={active_status.pid} "
                f"service={active_status.service_name} stage={active_status.stage} "
                f"chapter={active_status.chapter_num} ({lock_path})"
            )
        super().__init__(message)


def _lock_fd(fd: int) -> None:
    if sys.platform == "win32":
        import msvcrt

        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock_fd(fd: int) -> None:
    if sys.platform == "win32":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_UN)


class RunnerLock:
    def __init__(self, lock_path: Path, status_path: Path | None = None) -> None:
        self.lock_path = lock_path
        self.status_path = status_path
        self._fd: int | None = None

    def acquire(self) -> None:
        if self._fd is not None:
            return
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            # Windows byte-range locking needs an existing byte in the region.
            if sys.platform == "win32" and os.fstat(fd).st_size == 0:
                os.write(fd, b"\0")
            os.lseek(fd, 0, os.SEEK_SET)
            _lock_fd(fd)
        except OSError:
            os.close(fd)
            active = (
                read_runner_status(self.status_path) if self.status_path is not None else None
            )
            raise RunnerLockError(self.lock_path, active) from None
        self._fd = fd

    def release(self) -> None:
        fd = self._fd
        if fd is None:
            return
        self._fd = None
        try:
            _unlock_fd(fd)
        finally:
            os.close(fd)

    def __enter__(self) -> Self:
        self.acquire()
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()


def is_lock_held(lock_path: Path) -> bool:
    try:
        fd = os.open(lock_path, os.O_RDWR)
    except OSError:
        return False
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        if sys.platform == "win32" and os.fstat(fd).st_size == 0:
            return False
        try:
            _lock_fd(fd)
        except OSError:
            return True
        _unlock_fd(fd)
        return False
    finally:
        os.close(fd)


def write_pause_request(path: Path) -> None:
    payload = datetime.now(UTC).isoformat().encode("utf-8")
    atomic_write_bytes(path, payload)


def has_pause_request(path: Path) -> bool:
    return path.exists()


def clear_pause_request(path: Path) -> None:
    path.unlink(missing_ok=True)

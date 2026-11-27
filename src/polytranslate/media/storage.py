"""Temporary media files on the shared volume (DEC-04, S-12).

The listener writes, the deliverer reads, the janitor deletes. The database keeps relative
paths (``<user_id>/<media_id>``), so the volume can be mounted anywhere. A file is written under
a ``.part`` name first and renamed only when it is complete, so a reader never sees half a
file. The size limit is enforced while reading, because Telegram does not always say the size.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import secrets
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Final

from polytranslate.core.errors import PolyTranslateError

PART_SUFFIX: Final = ".part"
_DIR_MODE: Final = 0o700
_FILE_MODE: Final = 0o600
_OPEN_FLAGS: Final = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)


class MediaTooLargeError(PolyTranslateError):
    """The download went over the size limit; the partial file was removed."""


def _check_size(size: int, max_bytes: int) -> None:
    if size > max_bytes:
        raise MediaTooLargeError("media over the size limit")


class MediaStorage:
    def __init__(self, root: Path) -> None:
        self._root = root

    @property
    def root(self) -> Path:
        return self._root

    @staticmethod
    def relative_path(user_id: int, media_id: int) -> str:
        if user_id <= 0 or media_id <= 0:
            raise ValueError("ids must be positive")
        return f"{user_id}/{media_id}"

    def resolve(self, relative: str) -> Path:
        """Absolute path of a stored file. Anything outside the root is refused."""
        root = self._root.resolve()
        path = (root / relative).resolve()
        if path == root or not path.is_relative_to(root):
            raise ValueError("media path outside the storage root")
        return path

    async def write(self, relative: str, chunks: AsyncIterator[bytes], *, max_bytes: int) -> int:
        """Store the stream under ``relative`` and return its size.

        Raises :class:`MediaTooLargeError` past ``max_bytes`` and ``OSError`` for disk trouble;
        in both cases nothing is left behind. An existing file is replaced (a retry after a
        crash downloads the same media again).
        """
        target = self.resolve(relative)
        part = target.with_name(f"{target.name}.{secrets.token_hex(4)}{PART_SUFFIX}")
        size = 0
        try:
            await asyncio.to_thread(
                target.parent.mkdir, mode=_DIR_MODE, parents=True, exist_ok=True
            )
            fd = await asyncio.to_thread(os.open, part, _OPEN_FLAGS, _FILE_MODE)
            with os.fdopen(fd, "wb") as handle:
                async for chunk in chunks:
                    size += len(chunk)
                    _check_size(size, max_bytes)
                    await asyncio.to_thread(handle.write, chunk)
            await asyncio.to_thread(os.replace, part, target)
        except BaseException:
            with contextlib.suppress(OSError):
                part.unlink(missing_ok=True)
            raise
        finally:
            aclose = getattr(chunks, "aclose", None)
            if aclose is not None:
                with contextlib.suppress(Exception):
                    await aclose()
        return size

    async def remove(self, relative: str) -> bool:
        """Delete one file; False when it was already gone."""
        path = self.resolve(relative)
        try:
            await asyncio.to_thread(path.unlink)
        except FileNotFoundError:
            return False
        return True

    def sweep(self, *, older_than_s: float, now: float | None = None) -> int:
        """Delete files and empty folders older than ``older_than_s``. Blocking: run in a thread.

        The safety net for files no row points to any more (a crash between download and
        bookkeeping, partial downloads, rows deleted with their messages).
        """
        if not self._root.is_dir():
            return 0
        cutoff = (time.time() if now is None else now) - older_than_s
        removed = 0
        for dirpath, _dirnames, filenames in os.walk(self._root, topdown=False):
            folder = Path(dirpath)
            for name in filenames:
                path = folder / name
                with contextlib.suppress(FileNotFoundError):
                    if path.is_symlink() or path.lstat().st_mtime < cutoff:
                        path.unlink()
                        removed += 1
            if folder != self._root:
                # Only old folders: a fresh one may be about to receive a download.
                with contextlib.suppress(OSError):
                    if folder.stat().st_mtime < cutoff:
                        folder.rmdir()  # fails while the folder still holds files
        return removed

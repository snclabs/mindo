"""Folders and files that only the account running mindo can read or write."""

import errno
import os
import stat
from pathlib import Path
from typing import BinaryIO

_FOLDER = 0o700
_FILE = 0o600
# What opening a path gives when it is a link, or not the kind of thing asked for.
_NOT_ACCEPTED = (errno.ELOOP, errno.EMLINK, errno.ENOTDIR, errno.EISDIR, errno.ENXIO)


class FileRefused(OSError):
    """The path cannot be kept private: it is a link, not the right kind, or someone else's."""


def _opened(path: str | os.PathLike[str], flags: int, mode: int = 0) -> int:
    """Open the path itself, never what a link at that path points to."""
    try:
        return os.open(path, flags | os.O_NOFOLLOW | os.O_CLOEXEC, mode)
    except OSError as error:
        if error.errno in _NOT_ACCEPTED:
            raise FileRefused(
                error.errno, "is a link, or not a regular file or folder", os.fspath(path)
            ) from error
        raise


def _keep_private(handle: int, path: str | os.PathLike[str], mode: int) -> None:
    found = os.fstat(handle)
    if found.st_uid != os.geteuid():
        raise FileRefused(errno.EPERM, "belongs to another account", os.fspath(path))
    if stat.S_IMODE(found.st_mode) != mode:
        os.fchmod(handle, mode)


def private_dir(path: str | os.PathLike[str]) -> Path:
    """Make the folder, and the folders above it that are missing, for this account only.

    A folder that is already there is tightened; the folders above it are left as they are.
    """
    target = Path(os.path.abspath(path))
    missing: list[Path] = []
    here = target
    while not os.path.lexists(here):
        missing.append(here)
        here = here.parent
    for folder in reversed(missing):
        try:
            os.mkdir(folder, _FOLDER)
        except FileExistsError:
            continue  # made by someone else just now; the target is checked below anyway
        except NotADirectoryError as error:
            raise FileRefused(
                error.errno, "is below something that is not a folder", os.fspath(folder)
            ) from error
        os.chmod(folder, _FOLDER)  # a umask can take away even the owner's own access
    handle = _opened(target, os.O_RDONLY | os.O_DIRECTORY)
    try:
        _keep_private(handle, target, _FOLDER)
    finally:
        os.close(handle)
    return target


def open_private(path: str | os.PathLike[str]) -> BinaryIO:
    """Open the file for writing from its start, for this account only.

    The file is made if it is missing. One that is already there is tightened before its
    old content is dropped.
    """
    # Without O_NONBLOCK, opening a pipe that nobody reads would wait for ever.
    handle = _opened(path, os.O_WRONLY | os.O_CREAT | os.O_NONBLOCK, _FILE)
    try:
        if not stat.S_ISREG(os.fstat(handle).st_mode):
            raise FileRefused(errno.EINVAL, "is not a regular file", os.fspath(path))
        _keep_private(handle, path, _FILE)
        os.ftruncate(handle, 0)
        return os.fdopen(handle, "wb")
    except BaseException:
        os.close(handle)
        raise


def write_private(path: str | os.PathLike[str], data: bytes) -> None:
    """Write the file, replacing what it held, for this account only."""
    with open_private(path) as out:
        out.write(data)

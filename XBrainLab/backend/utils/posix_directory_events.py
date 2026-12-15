"""Short-lived directory rename notifications for a single multi-file read."""

from __future__ import annotations

import ctypes
import errno
import importlib
import os
import struct
import sys
from collections.abc import Callable, Iterable
from contextlib import ExitStack
from pathlib import Path


def _linux_directory_moves(
    directories: Iterable[Path], stack: ExitStack, fallback: list[Path]
) -> Callable[[], bool]:
    libc = ctypes.CDLL(None, use_errno=True)
    fd = libc.inotify_init1(getattr(os, "O_CLOEXEC", 0))
    if fd < 0:
        error = ctypes.get_errno()
        if error == errno.EMFILE:  # Includes the per-user inotify instance quota.
            fallback.extend(directories)
            return lambda: False
        raise OSError(error, "Cannot monitor import directories.")
    stack.callback(os.close, fd)
    os.set_blocking(fd, False)
    # linux/inotify.h: IN_DELETE_SELF | IN_MOVE_SELF | IN_ONLYDIR | IN_DONT_FOLLOW
    mask = 0x400 | 0x800 | 0x01000000 | 0x02000000
    children: dict[int, set[bytes]] = {}
    for path in directories:
        if libc.inotify_add_watch(fd, os.fsencode(path), mask) >= 0:
            continue
        error = ctypes.get_errno()
        if error not in {errno.EACCES, errno.ENOSPC}:
            raise OSError(error, "Cannot monitor import directory.", path)
        # Traversal-only directories may still be observed by name from above.
        watch = libc.inotify_add_watch(
            fd, os.fsencode(path.parent), mask | _CHILD_REMOVED
        )
        if watch < 0:
            fallback.append(path)
        else:
            children.setdefault(watch, set()).add(os.fsencode(path.name))
    return lambda: _has_directory_event(fd, children)


# inotify_event header and IN_MOVED_FROM | IN_DELETE from linux/inotify.h.
_EVENT = struct.Struct("iIII")
_CHILD_REMOVED = 0x40 | 0x200


def _has_directory_event(fd: int, children: dict[int, set[bytes]]) -> bool:
    # Lost watches, overflow and all events on the directory itself invalidate it.
    while True:
        try:
            data = os.read(fd, 65536)
        except BlockingIOError:
            return False
        if not data:
            return True
        offset = 0
        while offset < len(data):
            watch, mask, _, length = _EVENT.unpack_from(data, offset)
            offset += _EVENT.size
            if not mask & _CHILD_REMOVED:
                return True
            name = data[offset : offset + length].rstrip(b"\0")
            if name in children[watch]:
                return True
            offset += length


def _mac_directory_moves(
    directories: Iterable[Path], stack: ExitStack, fallback: list[Path]
) -> Callable[[], bool]:
    select = importlib.import_module("select")
    queue = select.kqueue()
    stack.callback(queue.close)
    flags = select.KQ_NOTE_DELETE | select.KQ_NOTE_RENAME | select.KQ_NOTE_REVOKE
    # Leave descriptors for the actual recordings, including on low-limit hosts.
    resource = importlib.import_module("resource")
    limit = resource.getrlimit(resource.RLIMIT_NOFILE)[0]
    for index, path in enumerate(directories):
        if 0 < limit <= 2 * (index + 1):
            fallback.append(path)
            continue
        try:
            fd = os.open(path, getattr(os, "O_EVTONLY", os.O_RDONLY))
        except PermissionError:
            fallback.append(path)
            continue
        stack.callback(os.close, fd)
        event = select.kevent(
            fd, filter=select.KQ_FILTER_VNODE, flags=select.KQ_EV_ADD, fflags=flags
        )
        queue.control([event], 0, 0)
    return lambda: bool(queue.control(None, 1, 0))


def observe_directory_moves(
    directories: Iterable[Path], stack: ExitStack, fallback: list[Path]
) -> Callable[[], bool]:
    """Notify on directory moves, recording any paths needing metadata checks."""
    if sys.platform == "linux":
        return _linux_directory_moves(directories, stack, fallback)
    if sys.platform == "darwin":
        return _mac_directory_moves(directories, stack, fallback)
    fallback.extend(directories)
    return lambda: False

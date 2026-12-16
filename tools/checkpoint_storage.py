"""Measure retained compiler files in quiescent, trusted benchmark targets."""
import os
from pathlib import Path
import stat


GRAPH = "skyforge-spare-graph-v2"
INPUTS = "skyforge-retired-inputs-v1"
POOL = ".sf-objects-v1"


if os.name == "nt":
    import ctypes
    from ctypes import wintypes as w
    import msvcrt

    class _StandardInfo(ctypes.Structure):
        _fields_ = (("allocation", ctypes.c_int64), ("length", ctypes.c_int64),
                    ("links", w.DWORD), ("deleting", w.BOOLEAN), ("directory", w.BOOLEAN))

    _standard = ctypes.WinDLL("kernel32", use_last_error=True).GetFileInformationByHandleEx
    _standard.argtypes = (w.HANDLE, ctypes.c_int, ctypes.POINTER(_StandardInfo), w.DWORD)
    _standard.restype = w.BOOL


def allocation(file, meta):
    if os.name != "nt":
        return meta.st_blocks * 512
    # FileStandardInfo measures allocated file data, including cluster
    # rounding. Read size and link count again on the very same handle.
    info = _StandardInfo()
    if not _standard(msvcrt.get_osfhandle(file.fileno()), 1, ctypes.byref(info), ctypes.sizeof(info)):
        raise ctypes.WinError(ctypes.get_last_error())
    if (info.directory or info.deleting or info.allocation < 0
            or (info.length, info.links) != (meta.st_size, meta.st_nlink)):
        raise ValueError("checkpoint changed during storage measurement")
    return info.allocation


def files(root):
    # Only visit regular directories. On Windows a junction can point
    # outside the requested target even when it isn't a symbolic link.
    with os.scandir(root) as entries:
        for entry in entries:
            if entry.is_symlink() or (os.name == "nt" and
                    entry.stat(follow_symlinks=False).st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                continue
            if entry.is_dir(follow_symlinks=False):
                if entry.name in (INPUTS, POOL):
                    for item in Path(entry.path).iterdir():
                        yield ("inputs" if entry.name == INPUTS else "pool"), item
                else:
                    yield from files(entry.path)
            elif entry.name == GRAPH:
                yield "graph", Path(entry.path)


def measure(roots):
    by_kind = {name: {} for name in ("graph", "inputs", "pool", "combined")}
    for root in roots:
        for name, path in files(root):
            before = path.lstat()
            if (not stat.S_ISREG(before.st_mode) or not before.st_ino
                    or getattr(before, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                raise ValueError("unexpected checkpoint entry")
            with path.open("rb", buffering=0) as file:
                meta = os.fstat(file.fileno())
                if not os.path.samestat(before, meta):
                    raise ValueError("checkpoint replaced during storage measurement")
                size = allocation(file, meta)
            key = (meta.st_dev, meta.st_ino)
            attrs = (meta.st_size, size, meta.st_nlink)
            # A retained linker input can also appear in the retired
            # directory. Count that allocation once across both sets.
            for group in (by_kind[name], by_kind["combined"]):
                previous = group.get(key)
                if previous and previous[:3] != attrs:
                    raise ValueError("inconsistent checkpoint file")
                count = (previous[3] if previous else 0) + 1
                if count > meta.st_nlink:
                    raise ValueError("overlapping roots or checkpoint changed during measurement")
                group[key] = (*attrs, count)

    result = {}
    for name, group in by_kind.items():
        rows = group.values()
        result[name] = dict(
            names=sum(n for _, _, _, n in rows),
            logical_bytes=sum(length * n for length, _, _, n in rows),
            unique_files=len(group),
            unique_bytes=sum(length for length, _, _, _ in rows),
            allocated_bytes=sum(size for _, size, _, _ in rows),
            exclusive_bytes=sum(size for _, size, links, n in rows if links == n),
        )
    return result

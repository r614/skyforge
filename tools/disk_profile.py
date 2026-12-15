"""Optional Windows PDH counters for a benchmark's logical drive and host."""
from contextlib import contextmanager
import ctypes as c
import math
import re
from time import perf_counter_ns


# PDH_FMT_COUNTERVALUE with its union selected by PDH_FMT_DOUBLE.
class Value(c.Structure):
    _fields_ = [("status", c.c_uint32), ("value", c.c_double)]


def drive_name(drives):
    unique = {d.upper() for d in drives}
    if len(unique) != 1 or not re.fullmatch("[A-Z]:", next(iter(unique))):
        raise ValueError("--disk-profile requires one local benchmark drive letter")
    return unique.pop()


def paths(drive):
    disk = rf"\LogicalDisk({drive})" + "\\"
    return {
        "queue": disk + "Current Disk Queue Length",
        "avg_queue": disk + "Avg. Disk Queue Length",
        "read_s": disk + "Avg. Disk sec/Read",
        "write_s": disk + "Avg. Disk sec/Write",
        "reads_per_s": disk + "Disk Reads/sec",
        "writes_per_s": disk + "Disk Writes/sec",
        "read_bytes_per_s": disk + "Disk Read Bytes/sec",
        "write_bytes_per_s": disk + "Disk Write Bytes/sec",
        "host_modified_bytes": r"\Memory\Modified Page List Bytes",
        "host_pages_in_per_s": r"\Memory\Pages Input/sec",
        "host_pages_out_per_s": r"\Memory\Pages Output/sec",
    }


def check(status, name):
    if status:
        raise OSError(f"PDH {name} failed (0x{status:08x})")


def peaks(timeline):
    """The first point is the baseline. Short waves may have no second point."""
    if not isinstance(timeline, list) or not timeline or "disk" in timeline[0]:
        raise ValueError("missing disk baseline")
    expected = set(paths("C:")) | {"sample_us"}
    values = []
    for previous, point in zip(timeline, timeline[1:]):
        data = point.get("disk")
        if (not isinstance(data, dict) or data.keys() != expected or point["us"] <= previous["us"]
                or any(type(v) not in (int, float) or not math.isfinite(v) or v < 0 for v in data.values())):
            raise ValueError("invalid disk sample")
        values.append(data)
    if not values:
        return {}
    return {
        "drive_max_queue": max(d["queue"] for d in values),
        "drive_max_avg_queue": max(d["avg_queue"] for d in values),
        "drive_max_avg_read_ms": max(d["read_s"] for d in values) * 1000,
        "drive_max_avg_write_ms": max(d["write_s"] for d in values) * 1000,
        "host_max_modified_mib": max(d["host_modified_bytes"] for d in values) / 2**20,
        "disk_max_sample_ms": max(d["sample_us"] for d in values) / 1000,
    }


@contextmanager
def counters(drives):
    """One query per worker. No component names or paths enter the report."""
    drive = drive_name(drives)
    dll = c.WinDLL("pdh.dll", winmode=0x800)  # LOAD_LIBRARY_SEARCH_SYSTEM32
    handle = c.c_void_p

    def bind(name, *types):
        fn = getattr(dll, "Pdh" + name)
        fn.argtypes = types
        fn.restype = c.c_uint32
        return fn

    new = bind("OpenQueryW", c.c_wchar_p, c.c_size_t, c.POINTER(handle))
    add = bind("AddEnglishCounterW", handle, c.c_wchar_p, c.c_size_t, c.POINTER(handle))
    collect = bind("CollectQueryData", handle)
    read = bind("GetFormattedCounterValue", handle, c.c_uint32, c.POINTER(c.c_uint32), c.POINTER(Value))
    close = bind("CloseQuery", handle)
    query = handle()
    check(new(None, 0, c.byref(query)), "open")
    try:
        fields = {}
        for name, path in paths(drive).items():
            counter = handle()
            check(add(query, path, 0, c.byref(counter)), name)
            fields[name] = counter

        def sample(*, prime=False):
            begin = perf_counter_ns()
            check(collect(query), "collect")
            if prime:
                return
            result = {}
            for name, counter in fields.items():
                data = Value()
                # PDH_FMT_DOUBLE | PDH_FMT_NOCAP100. Both NEW_DATA (1) and
                # VALID_DATA (0) are usable, even when a value is unchanged.
                check(read(counter, 0x8200, None, c.byref(data)), name)
                if data.status > 1 or not math.isfinite(data.value) or data.value < 0:
                    raise ValueError(f"invalid {name} sample (0x{data.status:08x})")
                result[name] = round(data.value, 8)
            result["sample_us"] = (perf_counter_ns() - begin) // 1000
            return result

        yield sample
    finally:
        check(close(query), "close")

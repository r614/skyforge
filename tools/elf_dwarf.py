"""Differential ELF experiment for profile_elf.py, never used to supply a Cargo output.

A regular link is always the independent reference. The fast link recomputes all
allocated data, including addresses. Only the private image keeps its DWARF.
A layout match alone cannot establish that the old relocations are still valid.
"""
from collections import defaultdict
from pathlib import Path
import json
import os
import shutil
import struct
import subprocess
import time

HELPER = Path(__file__).resolve().parents[1] / "target/elf-probe/release/skyforge-elf-probe"
DEBUG = (".debug_abbrev", ".debug_info", ".debug_aranges", ".debug_ranges", ".debug_str", ".debug_line")
TAIL = (".symtab", ".shstrtab", ".strtab")
MIB = 1024 * 1024


def require(condition, message):
    if not condition:
        raise ValueError(message)


def read_at(stream, start, size):
    stream.seek(start)
    data = stream.read(size)
    require(len(data) == size, "truncated ELF")
    return data


class Layout:
    """Just the ELF64 section layout emitted by the pinned GNU-flavor LLD."""
    def __init__(self, stream, full):
        self.size = stream.seek(0, os.SEEK_END)
        require(64 <= self.size <= 128 * MIB, "unexpected ELF size")
        self.header = read_at(stream, 0, 64)
        require(self.header[:7] == b"\x7fELF\x02\x01\x01"
                and struct.unpack_from("<HH", self.header, 16) == (3, 62), "expected x86-64 PIE")
        self.table, = struct.unpack_from("<Q", self.header, 40)
        stride, count, names = struct.unpack_from("<HHH", self.header, 58)
        require(stride == 64 and 5 < count <= 256 and names == count - 2
                and self.table + 64 * count == self.size, "unexpected ELF section table")
        self.raw = read_at(stream, self.table, 64 * count)
        rows = list(struct.iter_unpack("<IIQQQQIIQQ", self.raw))
        start, size = rows[names][4:6]
        require(size <= 65536 and start + size <= self.table, "section names too large")
        names = read_at(stream, start, size)
        self.rows = {}
        for row in rows:
            end = names.find(b"\0", row[0])
            require(end >= 0, "invalid section name")
            name = names[row[0]:end].decode("ascii")
            require(name not in self.rows, "duplicate section")
            require(row[1] == 8 or row[4] + row[5] <= self.table, "invalid section extent")
            self.rows[name] = row
        tail = (".comment",) + (DEBUG if full else ()) + TAIL
        require(tuple(self.rows)[-len(tail):] == tail, "unsupported section layout")
        self.prefix = list(self.rows.items())[:-len(tail) + 1]
        self.end = sum(self.rows[".comment"][4:6])
        self.symbols, self.symbol_bytes = self.rows[".symtab"][4:6]
        self.strings, self.string_bytes = self.rows[".strtab"][4:6]
        require(self.end <= self.symbols and self.symbols + self.symbol_bytes == start
                and start + size == self.strings and self.strings + self.string_bytes <= self.table,
                "unsupported symbol layout")
        self.note, length = self.rows[".note.gnu.build-id"][4:6]
        require(length == 36 and self.note >= 64 and self.note + length <= self.end
                and read_at(stream, self.note, 16) == struct.pack("<III4s", 4, 20, 3, b"GNU\0"),
                "unknown build ID format")
        if full:
            offset = self.end
            for name in DEBUG:
                row = self.rows[name]
                require(row[1] == 1 and not (row[2] & 2) and row[4] == offset, "unexpected DWARF")
                offset += row[5]
            require(self.symbols == (offset + 7) & ~7, "unexpected DWARF padding")
        else:
            require(read_at(stream, self.note + 16, 20) == bytes(20), "expected empty ID")


def build_id(image, first=0, reused=b""):
    hashes = subprocess.check_output([HELPER, image, str(first)], input=reused)
    count = (image.stat().st_size + MIB - 1) // MIB
    require(len(hashes) == (1 + count) * 20, "unexpected build ID response")
    return hashes[:20], hashes[20:]


def reusable_chunks(layout):
    return (layout.end + MIB - 1) // MIB, layout.symbols // MIB


def snapshot(output, private, chunks):
    shutil.copy2(output, private)
    if chunks is None:
        return
    with private.open("rb") as stream:
        first, end = reusable_chunks(Layout(stream, True))
    # Only whole interior chunks. The first and final chunks also cover
    # changing bytes, so their hashes must never be cached.
    require(0 < first < end, "no interior debug chunks")
    _, hashes = build_id(private)
    chunks.write_bytes(hashes[first * 20:end * 20])


def update(private, stripped, chunks):
    # The ordinary executable is never an argument here. Change only an
    # unlinked copy in the disposable probe directory, between executions.
    require(private.stat().st_nlink == 1 and not private.is_symlink()
            and not private.samefile(stripped), "expected private image")
    with private.open("r+b") as target, stripped.open("rb") as quick:
        base, new = Layout(target, True), Layout(quick, False)
        require(base.header[:40] == new.header[:40] and base.header[48:60] == new.header[48:60]
                and base.prefix == new.prefix and base.symbol_bytes == new.symbol_bytes,
                "allocated image or symbol layout changed")
        table = (base.strings + new.string_bytes + 7) & ~7
        require(table + len(base.raw) <= 128 * MIB, "image too large")
        header, rows = bytearray(base.header), bytearray(base.raw)
        struct.pack_into("<Q", header, 40, table)
        struct.pack_into("<Q", rows, len(rows) - 64 + 32, new.string_bytes)
        target.seek(0)
        target.write(header)
        target.write(read_at(quick, 64, base.end - 64))
        # Leave the DWARF and the original section-name table in place.
        target.seek(base.symbols)
        target.write(read_at(quick, new.symbols, new.symbol_bytes))
        target.seek(base.strings)
        target.write(read_at(quick, new.strings, new.string_bytes))
        target.write(bytes(table - target.tell()))
        target.write(rows)
        target.truncate()
        target.flush()
        if chunks is None:
            first, end = 0, 0
            descriptor, _ = build_id(private)
        else:
            first, end = reusable_chunks(base)
            require(0 < first < end and chunks.stat().st_size == 20 * (end - first),
                    "wrong chunk count")
            descriptor, _ = build_id(private, first, chunks.read_bytes())
        target.seek(base.note + 16)
        target.write(descriptor)
        return dict(retained_bytes=base.symbols - base.end, image_bytes=target.seek(0, 2),
                    saved_hashes=end - first)


def inputs(depfile, trace, args, selected):
    """Preserve dependency order and the ordered member selection, including duplicates."""
    lines = depfile.read_text().partition("\n\n")[0].split(" \\\n ")
    require(lines[0].endswith(":") and len(lines) > 1, "missing linker dependency list")
    paths = lines[1:]
    require(all(not any(c in p for c in "\t\n\\() ") and p for p in paths),
            "unsupported linker dependency path")
    members = defaultdict(list)
    ordered = []
    for entry in trace.splitlines():
        if ".rlib(" in entry:
            archive, name = entry[:-1].rsplit("(", 1)
            require(archive in paths and entry.endswith(")") and name.endswith(".o")
                    and "\t" not in name, "unrecognized archive trace")
            members[archive].append(name)
            ordered.append(entry)
    require(members, "missing archive trace")
    # The temporary suffix of ordinary objects changes with each rustc.
    # Match by argument position and content. These are disposable copies.
    objects = {arg: index for index, arg in enumerate(args) if arg.endswith(".o")}
    names, reads = [], []
    for path in paths:
        if selected and path.endswith(".rlib"):
            if path not in members:
                continue
            reads.append("\t".join([path, *members[path]]))
        else:
            reads.append(path)
        names.append(objects.get(path, path))
    require(len(names) == len(set(names)) and set(objects).issubset(paths), "ambiguous inputs")
    lines = subprocess.check_output([HELPER], input="\n".join(reads) + "\n", text=True).splitlines()
    require(len(lines) == len(names), "missing digest")
    sizes, hashes = zip(*(line.split() for line in lines))
    return dict(inputs=len(names), bytes=sum(map(int, sizes)), members=len(ordered)), {
        "files": dict(zip(map(str, names), hashes)), "trace": ordered}


def changed(before, after):
    require(before["trace"] == after["trace"] and before["files"].keys() == after["files"].keys(),
            "link input selection changed")
    return [key for key, digest in before["files"].items() if digest != after["files"][key]]


def debug_sections(obj):
    # A quick rejection test only. Relocation results can change even if
    # every byte here matches, hence the separate full-image oracle.
    require(obj.stat().st_size <= 16 * MIB, "unexpected object size")
    data = obj.read_bytes()
    require(len(data) >= 64 and data[:6] == b"\x7fELF\x02\x01"
            and struct.unpack_from("<HH", data, 16) == (1, 62), "expected x86-64 object")
    table, = struct.unpack_from("<Q", data, 40)
    stride, count, names = struct.unpack_from("<HHH", data, 58)
    require(stride == 64 and 0 < names < count and table + 64 * count <= len(data),
            "invalid object headers")
    rows = list(struct.iter_unpack("<IIQQQQIIQQ", data[table:table + 64 * count]))

    def contents(row):
        offset, size = row[4:6]
        require(offset + size <= len(data), "object section out of bounds")
        return data[offset:offset + size]

    strings = contents(rows[names])
    debug = []
    for i, row in enumerate(rows):
        end = strings.find(b"\0", row[0])
        require(end >= 0, "bad name")
        name = strings[row[0]:end]
        if name.startswith((b".debug_", b".rela.debug_")):
            debug.append((i, name, contents(row)))
    require(debug, "no debug data in object")
    return debug


def same_bytes(a, b):
    with a.open("rb") as left, b.open("rb") as right:
        while True:
            part = left.read(MIB)
            if part != right.read(MIB):
                return False
            if not part:
                return True


def measure(operation):
    from profile_elf import child_cpu_ms

    def cpu():
        return time.process_time_ns() / 1e6 + child_cpu_ms()

    before, wall = cpu(), time.perf_counter_ns()
    result = operation()
    return result, dict(wall_ms=round((time.perf_counter_ns() - wall) / 1e6, 3),
                        cpu_ms=round(cpu() - before, 3))


def probe(cache, cc, args, step, output):
    from profile_elf import invoke

    deps = cache / "link.d"
    image, small = cache / "shadow", cache / "stripped"
    record, original = cache / "hashes", cache / "edited.o"
    chunks = None if (cache / "rehash").exists() else cache / "interior-hashes"
    row = dict(step=step)

    def trace(path, omit):
        cmd = [cc, *args, "-Wl,--trace,--dependency-file=" + str(deps)]
        cmd[cmd.index("-o") + 1] = path
        if omit:
            # The same size note keeps the original load layout. Recompute
            # the build ID after restoring all the requested debug sections.
            cmd.append("-Wl,--strip-debug,--build-id=0x" + "00" * 20)
        return subprocess.check_output(cmd, text=True)

    def fingerprints(log):
        results = {}
        for mode in (("all", "selected") if step % 2 else ("selected", "all")):
            (counts, stamp), costs = measure(lambda: inputs(deps, log, args, mode == "selected"))
            row[mode] = {**counts, **costs}
            results[mode] = stamp
        return results

    if step == 0:
        log, row["baseline"] = measure(lambda: trace(output, False))
        records = fingerprints(log)
        # Identify the one changing object in the disposable benchmark,
        # without knowing the position it will have on this machine.
        token = Path("skyforge.expected").read_bytes()
        matches = [i for i, arg in enumerate(args) if arg.endswith(".rcgu.o")
                   and b" skyforge-" + token + b"\0" in Path(arg).read_bytes()]
        require(len(matches) == 1, "expected one edited object")
        index, = matches
        record.write_text(json.dumps([index, records]))
        shutil.copyfile(args[index], original)
        _, row["snapshot"] = measure(lambda: snapshot(output, image, chunks))
        return row

    # Alternate the two actual link commands. All other timing is separate.
    if step % 2:
        row["ordinary"] = invoke(cc, args, output)
    log, row["link"] = measure(lambda: trace(small, True))
    if not step % 2:
        row["ordinary"] = invoke(cc, args, output)
    current = fingerprints(log)

    def check():
        index, previous = json.loads(record.read_text())
        require(args[index].endswith(".rcgu.o"), "moved object")
        for mode in ("all", "selected"):
            if changed(previous[mode], current[mode]) != [str(index)]:
                return False
        return debug_sections(original) == debug_sections(Path(args[index]))

    row["eligible"], row["checks"] = measure(check)
    if not row["eligible"]:
        # Confirm that rejecting the line-shift control was meaningful.
        with image.open("rb") as prev, output.open("rb") as reference:
            a, b = Layout(prev, True), Layout(reference, True)
            row["changed_debug"] = [name for name in DEBUG
                                    if read_at(prev, *a.rows[name][4:6])
                                    != read_at(reference, *b.rows[name][4:6])]
        return row
    layout, row["update"] = measure(lambda: update(image, small, chunks))
    row.update(layout)
    row["identical"], row["oracle"] = measure(lambda: same_bytes(output, image))
    require(row["identical"], "debug replay differs from independent final link")
    return row

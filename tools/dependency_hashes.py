"""Compare prepared Cargo dependency outputs outside timing.

The seed comparison uses rustc's internal metadata printer. The content
audit reads files only. Neither one is used for admission.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import re
import stat
import subprocess

import benchmark
import scaling


NAME = r"[\w]+-[0-9a-f]{16}"
HASH = r"[0-9a-f]{32}"


def decode(output):
    header, sep, body = output.partition("=External Dependencies=\n")
    row = re.search(rf"^name ({NAME})\nhash ({HASH}) ", header, re.M)
    if not row or not sep:
        raise ValueError("unrecognized rustc metadata header")
    deps = {}
    for line in body.splitlines():
        if not line.strip():
            continue
        dep = re.match(rf"\d+ ({NAME}) hash ({HASH}) ", line)
        if not dep or dep[1] in deps:
            raise ValueError("unrecognized or duplicate external dependency")
        deps[dep[1]] = dep[2]
    return row[1], row[2], deps


def changed(left, right):
    name, a, before = left
    other, b, after = right
    if name != other:
        raise ValueError("different crate identities")
    if a == b:
        return None
    return dict(crate=name, left=a, right=b,
                changed_inputs=sorted(k for k in before.keys() | after.keys() if before.get(k) != after.get(k)))


def inventory(tree, target):
    base = tree / "target" / target / "release/build"
    files = {}
    for file in base.glob("*/*/out/*.rlib"):
        if file.resolve(strict=True) != file or not file.is_file() or file.name in files:
            raise ValueError("ambiguous or redirected library")
        files[file.name] = file
    if not files:
        raise ValueError("prime both checkouts with bench_seeds first")
    return files


def content_inventory(tree, mode):
    target = tree / "target" / scaling.TARGETS[mode]
    if mode == "session":
        layouts = list(target.glob("skyforge-session*/*/release/build"))
        if len(layouts) != 1:
            raise ValueError("expected exactly one prepared session layout")
        base = layouts[0]
    else:
        base = target / "release/build"
    if base.resolve(strict=True) != base:
        raise ValueError("redirected build directory")
    files = {}
    for path in base.glob("*/*/out/*"):
        if path.suffix not in (".rlib", ".rmeta"):
            continue
        if path.resolve(strict=True) != path or not stat.S_ISREG(path.lstat().st_mode):
            raise ValueError("redirected or irregular dependency")
        files[path.relative_to(base)] = path
    if not files:
        raise ValueError("no prepared dependencies in the selected mode")
    return files


def byte_totals(inventories, extension):
    """Compare matching outputs. Lengths by file ID need not equal disk allocation."""
    names = sorted(k for k in inventories[0] if k.suffix == extension)
    if not names or any(set(names) != {k for k in items if k.suffix == extension}
                        for items in inventories[1:]):
        raise ValueError(f"expected the same set of {extension} outputs across checkouts")
    files = {}
    digests = set()
    logical = common = common_bytes = 0
    for name in names:
        values = set()
        for paths in inventories:
            path = paths[name]
            before = path.lstat()
            if not stat.S_ISREG(before.st_mode) or not before.st_ino or not before.st_size:
                raise ValueError("expected a nonempty file with a stable identity")
            key = (before.st_dev, before.st_ino)
            logical += before.st_size
            if key not in files:
                digest = scaling.sha(path)
                after = path.lstat()
                if (before.st_size != after.st_size or before.st_mtime_ns != after.st_mtime_ns
                        or key != (after.st_dev, after.st_ino)):
                    raise ValueError("dependency changed during audit")
                files[key] = (before.st_size, before.st_mtime_ns, digest)
            size, stamp, digest = files[key]
            if (size, stamp) != (before.st_size, before.st_mtime_ns):
                raise ValueError("inconsistent shared file")
            values.add((size, digest))
        digests.update(values)
        if len(values) == 1:
            common += 1
            common_bytes += next(iter(values))[0]
    file_bytes = sum(v[0] for v in files.values())
    content_bytes = sum(size for size, _ in digests)
    return dict(files_per_tree=len(names), paths=len(names) * len(inventories), identities=len(files),
                contents=len(digests), same_in_every_tree=common, common_bytes_per_tree=common_bytes,
                logical_bytes=logical, bytes_by_identity=file_bytes, bytes_by_digest=content_bytes,
                already_shared_bytes=logical - file_bytes, duplicate_bytes=file_bytes - content_bytes)


def audit(root, mode, count):
    info, _, _, trees = scaling.load(root, scaling.environment(root))
    if info["project"] != "cargo" or not 2 <= count <= len(trees):
        raise ValueError("use 2 or more prepared Cargo checkouts")
    inventories = [content_inventory(t, mode) for t in trees[:count]]
    return dict(project=info["project"], revision=info["revision"], mode=mode, checkouts=count,
                algorithm="sha256", rlib=byte_totals(inventories, ".rlib"),
                rmeta=byte_totals(inventories, ".rmeta"))


def compare(root, remap, wrapper_roots=None):
    env = scaling.environment(root)
    info, _, _, trees = scaling.load(root, env)
    if info["project"] != "cargo" or len(trees) < 2:
        raise ValueError("expected the Cargo fixture with at least two checkouts")
    target = "seedmap" if remap else "seed"
    if wrapper_roots is not None:
        from bench_seeds import wrapper_target
        if remap or not 2 <= wrapper_roots <= len(trees):
            raise ValueError("expected the number of roots in the wrapper run including the donor")
        target = wrapper_target(trees[:wrapper_roots])
    left, right = (inventory(t, target) for t in trees[:2])
    if left.keys() != right.keys():
        raise ValueError("library sets do not match, check the priming flags")

    def inspect(path):
        output = subprocess.check_output(["rustc", "-Zls=root", str(path)], text=True,
                                         env=dict(env, RUSTC_BOOTSTRAP="1"))
        return decode(output)

    def diff(name):
        a, b = left[name], right[name]
        if scaling.sha(a) == scaling.sha(b):
            return False, None
        return True, changed(inspect(a), inspect(b))

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(diff, sorted(left)))
    rows = [row for _, row in results if row]
    return dict(project=info["project"], revision=info["revision"], rustc=benchmark.output(env, "rustc", "-vV"),
                remap_dependencies=remap or wrapper_roots is not None, wrapper_roots=wrapper_roots,
                libraries=len(left), different_bytes=sum(v for v, _ in results),
                different_hashes=len(rows), without_changed_inputs=[r["crate"] for r in rows if not r["changed_inputs"]],
                differences=rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    paths = parser.add_mutually_exclusive_group()
    paths.add_argument("--remap-dependencies", action="store_true")
    paths.add_argument("--wrapper-roots", type=int, help="root count for --wrapper-maps, including the donor")
    paths.add_argument("--content", choices=scaling.TARGETS,
                       help="audit duplicate archives and metadata in this prepared scaling mode")
    parser.add_argument("--count", type=int, help="number of checkouts for --content (default 2)")
    args = parser.parse_args()
    root = args.root.resolve(strict=True)
    if args.content:
        result = audit(root, args.content, 2 if args.count is None else args.count)
    else:
        if args.count is not None:
            parser.error("--count requires --content")
        result = compare(root, args.remap_dependencies, args.wrapper_roots)
    print(json.dumps(result, indent=2))

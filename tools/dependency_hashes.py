"""Compare rlib metadata in two prepared bench_seeds checkouts, outside timing.

Requires the pinned rustc internal metadata printer. Never used for admission.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import re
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
    args = parser.parse_args()
    print(json.dumps(compare(args.root.resolve(strict=True), args.remap_dependencies, args.wrapper_roots), indent=2))

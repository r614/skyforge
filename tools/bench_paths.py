"""Measure Windows LINK path limits or recovery of detached retained objects."""
import argparse
from itertools import permutations
from pathlib import Path
import shutil
import subprocess
import tempfile
from time import perf_counter_ns

import benchmark
from build_experiment import DEST
import checkpoint_storage
from cpu_profile import CpuProfile
import input_costs
import oss
from rustc import STABLE
import scaling
from session_bench import Meter


LENGTHS = (144, 175, 176)
DRIVER = DEST / "skyforge-rustc.exe"
SUFFIX = "-0123456789abcdef"
ARGS = ("pathcase.rs", "--edition=2021", "--test", "-O", "-Cincremental=inc",
        "-Ccodegen-units=128", "-Cextra-filename=" + SUFFIX)


def folder(root, length):
    # Measure absolute output directory length including surrogate pairs.
    count = length - len(str(root).encode("utf-16-le")) // 2 - 1
    if count < 3:
        raise ValueError("use a shorter temporary root")
    return root / ("\U0001f332" + "x" * (count - 2))


def detach(tree, directory):
    """Copy this fixture's fresh pool, preserving names, modes, timestamps and bytes."""
    pool = directory / checkpoint_storage.POOL
    if pool.is_symlink() or pool.resolve(strict=True).parent != directory or not pool.is_relative_to(tree):
        raise ValueError("unexpected temporary object pool")
    with tempfile.TemporaryDirectory(dir=tree) as tmp:
        if Path(tmp).resolve().parent != tree:
            raise ValueError("unexpected scratch directory")
        saved = pool.rename(Path(tmp) / "saved")
        shutil.copytree(saved, pool)
        for file in saved.iterdir():
            copied = pool / file.name
            if copied.samefile(file) or copied.read_bytes() != file.read_bytes():
                raise RuntimeError("detached copy was not independent and identical")


def run(root, *, detached=False):
    env = dict(benchmark.environment(STABLE), SKYFORGE_TRACE="1", SKYFORGE_GRAPH_WRITES="checkpoint",
               SKYFORGE_CHECKPOINT_INTERVAL="3", SKYFORGE_BATCH_CGU="retain",
               SKYFORGE_BORROW_BITCODE="1", SKYFORGE_RECYCLE_INPUTS="1",
               SKYFORGE_OBJECT_STAGE="digest", SKYFORGE_MSVC_INCREMENTAL="force")
    lengths = {"control": 144, "unify": 144} if detached else {n: n for n in LENGTHS}
    trees = {arm: [root / f"case-{arm}-{i}" for i in range(3)] for arm in lengths}
    for arm, group in trees.items():
        for tree in group:
            folder(tree, lengths[arm]).mkdir(parents=True)
    meter = Meter(CpuProfile())
    study = (dict(detached=True, absolute_incremental=True, lengths=lengths, rounds=12)
             if detached else dict(lengths=LENGTHS, rounds=6))
    oss.emit(driver=scaling.sha(DRIVER), args=ARGS, rustc=benchmark.output(env, "rustc", "-vV"), agents=3, **study)
    functions = 128
    source = "\n".join(
        f"mod m{i} {{ #[inline(never)] pub fn f()->u32 {{ std::hint::black_box({i or 'VALUE'}) }} }}"
        for i in range(functions))
    source += '\n#[test] fn check() { assert_eq!(std::env::var("EXPECTED").unwrap(), ('
    source += "+".join(f"m{i}::f()" for i in range(functions)) + ').to_string()); }'

    def measure(arm, trial):
        n, group, child = lengths[arm], trees[arm], env.copy()
        if detached:
            child.update(SKYFORGE_PHASE_PROFILE="1", SKYFORGE_INPUT_IO="1",
                         SKYFORGE_CHECKPOINT_SESSION=f"{1 if trial < 0 else 2:016x}")
            if arm == "unify":
                child["SKYFORGE_UNIFY_OBJECTS"] = "1"
        for i, tree in enumerate(group):
            value = 1000 + 10 * trial + i
            (tree / ARGS[0]).write_text(source.replace("VALUE", str(value)), encoding="ascii")

        def compile_test(tree):
            # Checkpoint rotation checks the absolute incremental root
            # against rustc's resolved path before reserving any names.
            args = [f"-Cincremental={tree / 'inc'}" if detached and a == "-Cincremental=inc" else a for a in ARGS]
            start = perf_counter_ns()
            result = subprocess.run([DRIVER, *args, "--out-dir", folder(tree, n)], env=child, cwd=tree,
                                    capture_output=True, text=True, timeout=90)
            elapsed = (perf_counter_ns() - start) // 1000
            if result.returncode:
                raise RuntimeError(result.stderr[-2000:])
            return elapsed, result.stderr, {}

        usage, outputs = scaling.wave(group, compile_test, meter)
        steps, kept, batches = [], [], []
        for i, (tree, output) in enumerate(zip(group, outputs, strict=True)):
            directory = folder(tree, n)
            expected = str(1000 + 10 * trial + i + sum(range(functions)))
            subprocess.run([directory / f"pathcase{SUFFIX}.exe"], env=dict(env, EXPECTED=expected),
                           cwd=tree, stdout=subprocess.PIPE, timeout=30, check=True)
            reserved = "stage_reserved=1" in output
            step = scaling.checkpoint_step(output)
            batch = scaling.object_counters(output)
            batches.append(batch)
            retained = (batch or {}).get("retained_objects", 0)
            if trial > 0 and (reserved != (n < 176) or step != (trial % 3 if reserved else 0)
                              or bool(retained) != reserved):
                raise RuntimeError(f"unexpected reservation or reuse at {n}/{trial}: {output[-1800:]}")
            if list(directory.glob("*.--*")) or (directory / ".sf-temporaries").exists():
                raise RuntimeError("temporary reservation leaked")
            steps.append(step)
            kept.append(retained)
        if detached:
            usage.update(arm=arm, allocation=checkpoint_storage.measure(group))
            if trial > 0:
                usage["object_batches"] = batches
                usage["input_costs"] = [scaling.measurement(out, *input_costs.FIELDS) for out in outputs]
                input_costs.check(usage, len(group))
                for key in ("recycle_inputs", "unify_objects") if arm == "unify" else ("recycle_inputs",):
                    usage[key] = [scaling.measurement(out, *scaling.TABLE_FIELDS[key]) for out in outputs]
                    scaling.check_tables(key, usage[key], len(group), "1")
                scaling.check_recycled_inputs(dict(usage, checkpoint_steps=steps))
                for i, batch in enumerate(batches):
                    detached_count = batch["equal_aliases"]
                    if bool(detached_count) != (arm == "control" or trial <= 3):
                        raise RuntimeError(f"unexpected duplicate count for {arm}/{trial}: {batch}")
                    if arm == "unify":
                        linked = usage["unify_objects"][i]["unify_objects"]
                        if linked != (detached_count if trial == 3 else 0):
                            raise RuntimeError(f"expected {detached_count} duplicates at {arm}/{trial}, linked {linked}"
                                               f" with {usage['recycle_inputs'][i]}")
        oss.emit(trial=trial, length=n, checkpoint_steps=steps, retained_objects=kept, **usage)

    if detached:
        for arm, group in trees.items():
            measure(arm, -1)
            measure(arm, 0)
            for tree in group:
                detach(tree, folder(tree, lengths[arm]))
        for trial in range(1, 13):
            for arm in (trees if trial % 2 else reversed(trees)):
                measure(arm, trial)
        return
    for n in LENGTHS:
        measure(n, 0)
    for trial, order in enumerate(permutations(LENGTHS), 1):
        for n in order:
            measure(n, trial)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--detached", action="store_true", help="compare retained objects after rebuilding a pool")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="sf-path-") as temp:
        run(Path(temp).resolve(), detached=args.detached)

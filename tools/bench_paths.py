"""Exercise the Windows LINK path limit with synchronized, isolated test compilers."""
from itertools import permutations
from pathlib import Path
import subprocess
import tempfile
from time import perf_counter_ns

import benchmark
from build_experiment import DEST
from cpu_profile import CpuProfile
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


def run(root):
    env = dict(benchmark.environment(STABLE), SKYFORGE_TRACE="1", SKYFORGE_GRAPH_WRITES="checkpoint",
               SKYFORGE_CHECKPOINT_INTERVAL="3", SKYFORGE_BATCH_CGU="retain",
               SKYFORGE_BORROW_BITCODE="1", SKYFORGE_RECYCLE_INPUTS="1",
               SKYFORGE_OBJECT_STAGE="digest", SKYFORGE_MSVC_INCREMENTAL="force")
    trees = {n: [root / f"case-{n}-{i}" for i in range(3)] for n in LENGTHS}
    for n, group in trees.items():
        for tree in group:
            folder(tree, n).mkdir(parents=True)
    meter = Meter(CpuProfile())
    oss.emit(driver=scaling.sha(DRIVER), args=ARGS, rustc=benchmark.output(env, "rustc", "-vV"),
             agents=3, lengths=LENGTHS, rounds=6)
    functions = 128
    source = "\n".join(
        f"mod m{i} {{ #[inline(never)] pub fn f()->u32 {{ std::hint::black_box({i or 'VALUE'}) }} }}"
        for i in range(functions))
    source += '\n#[test] fn check() { assert_eq!(std::env::var("EXPECTED").unwrap(), ('
    source += "+".join(f"m{i}::f()" for i in range(functions)) + ').to_string()); }'

    def measure(n, trial):
        group = trees[n]
        for i, tree in enumerate(group):
            value = 1000 + 10 * trial + i
            (tree / ARGS[0]).write_text(source.replace("VALUE", str(value)), encoding="ascii")

        def compile_test(tree):
            start = perf_counter_ns()
            result = subprocess.run([DRIVER, *ARGS, "--out-dir", folder(tree, n)], env=env, cwd=tree,
                                    capture_output=True, text=True, timeout=90)
            elapsed = (perf_counter_ns() - start) // 1000
            if result.returncode:
                raise RuntimeError(result.stderr[-2000:])
            return elapsed, result.stderr, {}

        usage, outputs = scaling.wave(group, compile_test, meter)
        steps, kept = [], []
        for i, (tree, output) in enumerate(zip(group, outputs, strict=True)):
            directory = folder(tree, n)
            expected = str(1000 + 10 * trial + i + sum(range(functions)))
            subprocess.run([directory / f"pathcase{SUFFIX}.exe"], env=dict(env, EXPECTED=expected),
                           cwd=tree, stdout=subprocess.PIPE, timeout=30, check=True)
            reserved = "stage_reserved=1" in output
            step = scaling.checkpoint_step(output)
            batch = scaling.object_counters(output)
            retained = (batch or {}).get("retained_objects", 0)
            if trial and (reserved != (n < 176) or step != (trial % 3 if reserved else 0)
                          or bool(retained) != reserved):
                raise RuntimeError(f"unexpected reservation or reuse at {n}/{trial}: {output[-1800:]}")
            if list(directory.glob("*.--*")) or (directory / ".sf-temporaries").exists():
                raise RuntimeError("temporary reservation leaked")
            steps.append(step)
            kept.append(retained)
        oss.emit(trial=trial, length=n, checkpoint_steps=steps, retained_objects=kept, **usage)

    for n in LENGTHS:
        measure(n, 0)
    for trial, order in enumerate(permutations(LENGTHS), 1):
        for n in order:
            measure(n, trial)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="sf-path-") as temp:
        run(Path(temp).resolve())

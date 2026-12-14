"""Isolate cross-copy sccache misses on one registry dependency of upstream Cargo."""
from pathlib import Path
import subprocess
import tempfile

import benchmark
from compare import isolated_cache
import oss
from rustc import STABLE


def main():
    env = {k: v for k, v in benchmark.environment(STABLE).items()
           if not k.startswith("SCCACHE") and k != "RUST_LOG"}
    project = oss.PROJECTS["cargo"]
    with tempfile.TemporaryDirectory(prefix="sf-cache-probe-") as temp:
        root = Path(temp).resolve()
        env["CARGO_HOME"] = str(root / "home")
        trees, _, lock = oss.prepare(root, "cargo", project, env, 2, copies=True)
        base, a, b = trees
        oss.emit(revision=project.revision, lock_sha256=lock,
                 rustc=benchmark.output(env, "rustc", "-vV"),
                 sccache=benchmark.output(env, "sccache", "--version"))
        with isolated_cache(root, env) as (snapshot, _):
            # The upstream config resolves CARGO_RUSTC_CURRENT_DIR relative
            # to the checkout. Vary it ONLY for this leaf-crate diagnostic.
            for tree, fixed in ((a, False), (b, False), (a, False), (a, True), (b, True)):
                child = env.copy()
                if fixed:
                    child["CARGO_RUSTC_CURRENT_DIR"] = str(base)
                subprocess.run(["cargo", "clean", "--locked", "--offline", "--target-dir",
                                tree / "target"], cwd=tree, env=child, check=True)
                before = snapshot()
                subprocess.run(["cargo", "build", "--locked", "--offline", "--release",
                                "-p", "cfg-if"], cwd=tree, env=child, check=True)
                after = snapshot()
                diff = {key: after[key] - value for key, value in before.items()}
                if diff["cache_hits"] + diff["cache_misses"] != 1 or diff["cache_errors"]:
                    raise RuntimeError(f"expected one cacheable compilation: {diff}")
                oss.emit(copy=tree.name, fixed_directory=fixed, sccache=diff)


if __name__ == "__main__":
    main()

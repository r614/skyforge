"""Check allocator isolation, worker retirement and compiler recovery in a tiny WSL or Linux scope."""
import argparse
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile

from check_persistent import FOLDER, environment, run
from profile_edit import limit_cpus
from rustc_worker import BASE, WORKER, worker


def check(root, driver):
    args = [*BASE, "--crate-type=rlib"]
    env = dict(environment(), SKYFORGE_BACKEND_JOBS="1", SKYFORGE_WORKER_ARENAS="1")
    if any(k.startswith("MALLOC_") or k in ("LD_PRELOAD", "LD_AUDIT", "GLIBC_TUNABLES") for k in env):
        raise RuntimeError("run without allocator overrides")
    src = root / "work.rs"
    consumer = root / "consumer.rs"
    consumer.write_text("""
        fn main() {
            assert_eq!(work::version(), std::env::args().nth(1).unwrap());
            assert_eq!(work::setting(), std::env::var("MALLOC_ARENA_MAX").ok().as_deref());
        }
    """)

    def edit(value):
        src.write_text(f'pub fn version() -> &\'static str {{ "{value}" }}\n'
                       'pub fn setting() -> Option<&\'static str> { option_env!("MALLOC_ARENA_MAX") }\n')

    def verify(value, settings):
        run(["rustc", "consumer.rs", "--edition=2021", "--extern", "work=libwork.rlib"], root, settings)
        run([root / "consumer", value], root, settings)

    with worker(driver, args, root, env) as compile_request:
        for value in ("first", "second"):
            edit(value)
            log = compile_request()
            if value == "first" and "arena_limit_applied=1" not in log:
                raise RuntimeError(log[-800:])
            verify(value, env)

    # The kernel may reclaim pages above this soft limit. Never put the
    # user's shell, an existing daemon or the verification binary in it.
    edit("restricted")
    cmd = ["systemd-run", "--user", "--scope", "--quiet", "-p", "MemoryHigh=24M",
           driver, WORKER, *args]
    result = subprocess.run(cmd, input=b"R", env=env, cwd=root,
                            capture_output=True, check=True, timeout=60)
    log = result.stderr.decode(errors="replace")
    found = re.search(r"anon_swap_bytes=(\d+) worker_limit_bytes=(\d+)", log)
    if not found or result.stdout != b"\x00\x03" or not result.stderr.endswith(b"\x00\x03"):
        raise RuntimeError(f"expected a successful retired worker, check memory.high support: {log[-800:]}")
    observed, budget = map(int, found.groups())
    if not observed or budget > 3 * 2**20 or observed <= budget:
        raise RuntimeError("retirement did not reflect the active scope")
    verify("restricted", env)

    override = dict(env, MALLOC_ARENA_MAX="2")
    with worker(driver, args, root, override) as compile_request:
        edit("recovered")
        log = compile_request()
        if "arena_limit_applied" in log:
            raise RuntimeError("inherited allocator policy was overwritten")
        verify("recovered", override)
    print(json.dumps(dict(reused=True, retired=True, worker_limit_bytes=budget,
                          anon_swap_bytes=observed, recovered=True, override="preserved")))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--driver", type=Path, default=FOLDER / "skyforge-rustc")
    parser.add_argument("--cpus", type=int, nargs="+")
    opts = parser.parse_args()
    if sys.platform != "linux":
        parser.error("requires Linux, glibc and systemd user scopes")
    limit_cpus(opts.cpus)
    with tempfile.TemporaryDirectory() as tmp:
        check(Path(tmp), opts.driver.resolve())

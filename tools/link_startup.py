"""Separate process creation from execution in a no-input linker probe."""
import argparse
import json
from pathlib import Path
import subprocess
import sys
from time import perf_counter_ns, process_time_ns

from check_persistent import SUFFIX, cargo, environment
from profile_edit import limit_cpus
from rustc import STABLE


def measure(exe, options, settings):
    size = exe.stat().st_size
    cpu = process_time_ns()
    before = perf_counter_ns()
    with subprocess.Popen([exe, *options], env=settings, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as child:
        created = perf_counter_ns()
        parent = process_time_ns() - cpu
        try:
            output = child.communicate(timeout=10)[0]
        except subprocess.TimeoutExpired:
            child.kill()
            child.communicate()
            raise
        end = perf_counter_ns()
    # LINK prints its help and can exit with 1100 when given no inputs.
    if options == ["/?"]:
        valid = child.returncode in (0, 1100) and b"/INCREMENTAL" in output
    else:
        valid = child.returncode == 0 and b"LLD" in output
    if not valid:
        raise RuntimeError(f"unexpected {exe.name} response, exit {child.returncode}")
    return dict(tool=exe.name, file_bytes=size, returncode=child.returncode,
                spawn_us=(created - before) // 1000, spawn_parent_cpu_us=parent // 1000,
                wall_us=(end - before) // 1000)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--link", type=Path, help="also measure this Microsoft link.exe with /?")
    parser.add_argument("--cpus", type=int, nargs="+")
    args = parser.parse_args()
    limit_cpus(args.cpus)
    env = environment()
    rustc = cargo(env).with_name("rustc" + SUFFIX)
    version = subprocess.check_output([rustc, "-vV"], env=env, text=True)
    host, = [s.removeprefix("host: ") for s in version.splitlines() if s.startswith("host: ")]
    lld = rustc.parent.parent / "lib/rustlib" / host / "bin" / ("rust-lld" + SUFFIX)
    commands = [(lld, ["-flavor", "link" if sys.platform == "win32" else "gnu", "--version"])]
    if args.link:
        if sys.platform != "win32" or args.link.name.lower() != "link.exe":
            parser.error("--link requires Microsoft link.exe on Windows")
        commands.append((args.link.resolve(strict=True), ["/?"]))
    for step in range(5):
        for program, options in (commands if step % 2 else reversed(commands)):
            row = measure(program, options, env)
            if step:
                print(json.dumps(dict(host=host, rust=STABLE, cpus=args.cpus, step=step, **row)))

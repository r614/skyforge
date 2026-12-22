"""Run Skyforge's synthetic and pinned OSS release tests. See docs/oss.md."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import platform
from statistics import median
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
PIN = "1.99.0"
PIN_HASH = "b940084d7eb6a299eb4bfeb8e34901bc051e7ac4"


def output(env, *args):
    result = subprocess.run(args, cwd=ROOT, env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, encoding="utf-8", errors="replace")
    if result.returncode:
        raise RuntimeError(result.stdout.strip())
    return result.stdout.strip()


def select_installed_toolchain(env, rustc):
    # The benchmarks invoke binaries directly. Rustup would normally
    # expand the short channel before starting Cargo, which fingerprints
    # $RUSTUP_HOME/toolchains/$RUSTUP_TOOLCHAIN/bin/rustc. An unresolved
    # channel silently disables Cargo's on-disk compiler probe cache.
    root = rustc.parent.parent
    if not root.is_absolute() or rustc.parent.name != "bin" or root.parent.name != "toolchains":
        raise RuntimeError(f"expected a toolchain returned by rustup which, got {rustc}")
    env.update(RUSTUP_HOME=str(root.parent.parent), RUSTUP_TOOLCHAIN=root.name)
    env.pop("CARGO_CACHE_RUSTC_INFO", None)


def clean_environment():
    # Keep PATH and installed toolchains, but never inherit a project
    # profile, wrapper, alternate output directory or test filter.
    return {k: v for k, v in os.environ.items()
            if not k.startswith(("SKYFORGE_", "CARGO_", "RUSTC_", "RUSTDOC_", "RUST_TEST_", "GIT_"))
            and k not in {"CARGO", "RUSTC", "RUSTDOC", "RUSTFLAGS", "RUSTDOCFLAGS", "RUST_LOG",
                          "MAKEFLAGS", "MFLAGS", "RIPGREP_CONFIG_PATH"}}


def environment(toolchain):
    env = clean_environment()
    # Ignore user Cargo config, including target-dir, profile and wrapper overrides.
    # Keep the registry cache across trials. Each measured target is still private.
    home = ROOT / "target" / "benchmark-cargo"
    if any((home / name).exists() for name in ("config", "config.toml")):
        raise RuntimeError(f"expected a Cargo home without configuration at {home}")
    env.update(CARGO_HOME=str(home),
               CARGO_TERM_COLOR="never", RUSTUP_TOOLCHAIN=toolchain, RUSTUP_AUTO_INSTALL="0")
    def installed(channel):
        return [Path(output(env, "rustup", "which", "--toolchain", channel, name))
                for name in ("rustc", "cargo")]

    try:
        bins = installed(toolchain)
    except RuntimeError as exc:
        if toolchain != PIN:
            raise RuntimeError(f"Use --toolchain with an installed toolchain.\n{exc}") from exc
        env["RUSTUP_TOOLCHAIN"] = "stable"
        bins = installed("stable")
    if bins[0].parent != bins[1].parent:
        raise RuntimeError("expected rustc and cargo in the same toolchain")
    env["PATH"] = os.pathsep.join([str(bins[0].parent), env["PATH"]])
    select_installed_toolchain(env, bins[0])
    if sys.platform == "linux":
        env["LD_LIBRARY_PATH"] = os.pathsep.join(filter(None, [
            str(bins[0].parent.parent / "lib"), env.get("LD_LIBRARY_PATH")]))
    # Verify the tools selected by name, as used in the actual workloads.
    for name, binary in zip(("rustc", "cargo"), bins):
        if output(env, name, "-vV") != output(env, binary, "-vV"):
            raise RuntimeError(f"{name} on PATH differs from {binary}")
    if toolchain == PIN:
        details = output(env, "rustc", "-vV").splitlines()
        if (f"release: {PIN}" not in details or f"commit-hash: {PIN_HASH}" not in details
                or f"release: {PIN}" not in output(env, "cargo", "-vV").splitlines()):
            raise RuntimeError(f"expected Rust {PIN} ({PIN_HASH[:9]}) and Cargo {PIN}, "
                               f"found {details[0]}. Use --toolchain to override.")
    return env


def commands(args, binary):
    counts = args.agents or ("1,2,3,4,8,16,32" if args.full else "1" if args.quick else "3")
    edits = str(args.edits if args.edits is not None else 1 if args.quick else 3)
    if args.suite != "oss":
        modes = "vanilla,incremental,scheduled,cold,share" if args.full else "scheduled,share"
        if args.sccache:
            modes += ",sccache"
        for workload in (["same"] if args.quick else ["same", "divergent"]):
            yield f"{workload}.txt", [str(binary), "skyforge", "benchmark", "--workload", workload,
                                      "--agents", counts, "--edits", edits, "--mode", modes]
    if args.suite != "synthetic":
        projects = args.projects or (["itoa"] if args.quick else ["itoa", "regex", "ripgrep"])
        # The large synthetic sweep does not imply 32 concurrent dependency graphs.
        for count in (args.agents or ("1" if args.quick else "3")).split(","):
            yield f"oss-{count}.jsonl", [sys.executable, str(ROOT / "tools" / "oss.py"), *projects,
                                         "--binary", str(binary), "--agents", count,
                                         "--edits", edits, "--jobs", "8", "--links", "2"]


def summary(directory, completed):
    """Keep the baseline and first wave separate from retained-target edits."""
    groups = {}
    for name in completed:
        for line in (directory / name).read_text(encoding="utf-8").splitlines():
            if name.endswith(".jsonl"):
                record = json.loads(line)
            else:
                record = dict(field.split("=", 1) for field in line.split() if "=" in field)
            if "wall_us" not in record:
                continue
            key = (record.get("project") or record["workload"], record["agents"], record["mode"])
            phase = {"seed": "seed", "0": "first"}.get(str(record["edit"]), "warm")
            groups.setdefault(key, {}).setdefault(phase, []).append(record)

    def seconds(samples, field):
        if not samples or any(field not in s for s in samples):
            return "—"
        return f"{median(int(s[field]) for s in samples) / 1e6:.3f}"

    lines = [
        "| Workload | Copies | Mode | Seed (s) | First (s) | Warm (s) | First CPU (s) | Warm CPU (s) |",
        "| --- | ---: | --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for (workload, copies, mode), phases in groups.items():
        wall = [seconds(phases.get(k), "wall_us") for k in ("seed", "first", "warm")]
        cpu = [seconds(phases.get(k), "cpu_us") for k in ("first", "warm")]
        lines.append("| " + " | ".join([workload, str(copies), mode, *wall, *cpu]) + " |")
    (directory / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    presets = parser.add_mutually_exclusive_group()
    presets.add_argument("--quick", action="store_true", help="one synthetic workload and itoa")
    presets.add_argument("--full", action="store_true", help="all projects and synthetic scaling sweep")
    parser.add_argument("--suite", choices=("synthetic", "oss", "both"), default="both")
    parser.add_argument("--projects", nargs="+", choices=("itoa", "regex", "ripgrep"),
                        help="restrict OSS projects")
    parser.add_argument("--agents", help="override counts for both suites, e.g. 1,2,4")
    parser.add_argument("--edits", type=int, help="warm edits per cohort (0..1000)")
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--sccache", action="store_true", help="include synthetic sccache mode")
    parser.add_argument("--toolchain", default=PIN, help=f"installed rustup toolchain (default {PIN})")
    parser.add_argument("--out", type=Path, help="new results directory")
    parser.add_argument("--check", action="store_true", help="print environment and plan without builds")
    args = parser.parse_args()
    if args.agents is not None:
        counts = args.agents.split(",")
        if len(set(counts)) != len(counts) or not set(counts).issubset(map(str, range(1, 33))):
            parser.error("--agents must list distinct counts in 1..32")
    if args.repeat < 1 or args.edits is not None and not 0 <= args.edits <= 1000:
        parser.error("require positive --repeat and 0..1000 --edits")
    if args.sccache and args.suite == "oss":
        parser.error("--sccache applies only to synthetic runs")
    if args.projects and args.suite == "synthetic":
        parser.error("--projects applies only to OSS runs")

    env = environment(args.toolchain)
    now = datetime.now(timezone.utc)
    dest = (args.out or ROOT / "target" / "benchmarks" / now.strftime("%Y%m%dT%H%M%S.%fZ")).resolve()
    build = dest / "build"
    binary = build / "release" / ("cargo-skyforge.exe" if os.name == "nt" else "cargo-skyforge")
    plan = dict(commands(args, binary))
    manifest = dict(started_utc=now.isoformat(), platform=platform.platform(),
                    machine=platform.machine(), cpu=platform.processor(), logical_cpus=os.cpu_count(),
                    python=platform.python_version(), requested_toolchain=args.toolchain,
                    rustup_toolchain=env["RUSTUP_TOOLCHAIN"],
                    rustc=output(env, "rustc", "-vV"), cargo=output(env, "cargo", "-vV"),
                    git=output(env, "git", "--version"), revision=output(env, "git", "rev-parse", "HEAD"),
                    dirty=bool(output(env, "git", "status", "--porcelain")),
                    commands=plan, repeat=args.repeat, completed=[])
    if args.sccache:
        manifest["sccache"] = output(env, "sccache", "--version")
    if args.check:
        print(json.dumps(manifest, indent=2))
        return
    dest.mkdir(parents=True, exist_ok=False)
    print(f"Saving results in {dest}", flush=True)

    def save():
        (dest / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    save()
    local = dict(env, CARGO_TARGET_DIR=str(build), CARGO_BUILD_BUILD_DIR=str(build))
    subprocess.run(["cargo", "build", "--release", "--locked", "--offline"],
                   cwd=ROOT, env=local, check=True)
    manifest["binary_sha256"] = hashlib.sha256(binary.read_bytes()).hexdigest()
    save()
    for trial in range(1, args.repeat + 1):
        for suffix, cmd in plan.items():
            path = dest / f"{trial:03}-{suffix}"
            print(f"Running {path.name}", flush=True)
            with path.open("xb") as raw, Path(str(path) + ".stderr").open("xb") as errors:
                result = subprocess.run(cmd, cwd=ROOT, env=env, stdout=raw, stderr=errors)
            if result.returncode:
                raise RuntimeError(f"{path.name} exited {result.returncode}. See {path}.stderr")
            manifest["completed"].append(path.name)
            save()
            summary(dest, manifest["completed"])


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, subprocess.CalledProcessError) as error:
        sys.exit(f"benchmark: {error}")

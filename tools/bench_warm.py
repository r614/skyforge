"""Reproduce the synchronized --no-run worktree comparison end to end."""
import argparse
from pathlib import Path
import shutil
import subprocess
import sys

from render_scaling import render
import scaling


def bench(args):
    copies = getattr(args, "copies", False)
    cgroup = getattr(args, "linux_cgroup", False)
    links = getattr(args, "link_jobs", None)
    pattern = getattr(args, "edit_pattern", "single")
    groups = getattr(args, "cgu_groups", None)
    mold = getattr(args, "mold", False)
    lld_jobs = getattr(args, "lld_jobs", None)
    if groups:
        if args.study != "local":
            raise ValueError("--cgu-groups requires the local study")
        scaling.launcher({"SKYFORGE_CGU_GROUPS": groups})
    if mold and (sys.platform != "linux" or not shutil.which("ld.mold")):
        raise ValueError("--mold needs Linux with ld.mold on PATH")
    if lld_jobs is not None and not 1 <= lld_jobs <= 255:
        raise ValueError("expected 1..255 LLD threads")
    if pattern != "single" and (args.project != "cargo" or args.study != "local"):
        raise ValueError("--edit-pattern requires the local Cargo study")
    if links is not None and not 1 <= links <= 255:
        raise ValueError("expected 1..255 link jobs")
    if copies and args.worktrees_root:
        raise ValueError("--copies and --worktrees-root are mutually exclusive")
    if cgroup and (sys.platform != "linux" or not shutil.which("systemd-run")):
        raise ValueError("--linux-cgroup requires Linux and systemd-run")
    widths = args.widths
    last = args.first_edit + len(widths) * (args.rounds + 1) - 1
    if (widths != sorted(set(widths)) or not 1 <= min(widths) <= max(widths) <= 32
            or args.rounds < 1 or args.first_edit < 1 or last > 65535 or args.batch < 1):
        raise ValueError("choose increasing worktree counts in 1..32 and valid edit numbers")
    if args.prepared and args.worktrees_root:
        raise ValueError("--worktrees-root only applies to new checkouts")
    for path in (scaling.DRIVER, scaling.CARGO, scaling.LAUNCHER):
        if not path.is_file():
            raise RuntimeError("run python tools/rustc.py --stable session-setup first")
    controls = [args.control] if args.control else ["cargo", "sccache"]
    modes = ["--modes", *controls, "session"] if args.control else []
    if "sccache" in controls and not shutil.which("sccache"):
        raise RuntimeError("sccache is missing. Use --control cargo for a two-way comparison.")
    windows = sys.platform == "win32"
    retained = args.study in ("retained", "rotation", "slots")
    incremental = args.incremental_link or args.study == "delta" or retained
    input_io = getattr(args, "input_io", False)
    if input_io and not retained:
        raise ValueError("--input-io requires retained, rotation or slots")
    if incremental and not windows:
        raise ValueError("this linker trial needs Windows MSVC")
    if args.timeline and not windows:
        raise ValueError("timeline sampling needs Windows Job counters")
    if args.disk_profile and not args.timeline:
        raise ValueError("--disk-profile requires --timeline")
    profile, changes = [], []
    pool = args.study in ("pool", "delta", "slots")
    if args.study != "local":
        if args.project != "cargo" or not windows:
            raise ValueError("the experimental compiler studies use Cargo on Windows MSVC")
        if args.study in ("function64", "feedback64"):
            profile = ["--codegen-units", "64"]
        if retained:
            changes = ["--graph-writes", "checkpoint", "--checkpoint-interval", "6",
                       "--metadata-view", "read", "--phase-profile", "--compact-resolver",
                       "--release-graph", "--borrow-bitcode"]
            if input_io:
                changes.append("--input-io")
            if pool:
                changes.extend(["--object-batch", "slots", "--stage-objects", "journal",
                                "--cgu-groups", "pool", "--edit-pattern", "module"])
            else:
                changes.extend(["--object-batch", "retain", "--stage-objects", "digest"])
                if args.study == "rotation":
                    changes.extend(["--graph-read", "read", "--query-view", "read", "--sysroot-view", "read",
                                    "--recycle-inputs", "--stream-driver", "--batch-driver"])
            scaling.launcher({"SKYFORGE_GRAPH_WRITES": "checkpoint"})
        elif args.study == "checkpoint":
            changes = ["--graph-writes", "checkpoint", "--object-batch",
                       "fused" if incremental else "overlap"]
            if incremental:
                changes.extend(["--stage-objects", "digest"])
            scaling.launcher({"SKYFORGE_GRAPH_WRITES": "checkpoint"})
        elif args.study == "function64":
            changes = ["--isolate-cgu", "one"]
            scaling.launcher({"SKYFORGE_CGU_ISOLATION": "one"})
        elif pool or args.study in ("module", "mixed", "feedback", "feedback64"):
            groups = "pool" if pool else "feedback"
            changes = ["--cgu-groups", groups]
            if pool or args.study in ("module", "mixed"):
                changes.extend(["--edit-pattern", "mixed" if args.study == "mixed" else "module"])
            if args.study == "delta":
                changes.extend(["--stage-objects", "delta"])
            scaling.launcher({"SKYFORGE_CGU_GROUPS": groups})
        else:
            raise ValueError("unknown study")
    if windows:
        import psutil  # Fail before priming if the measurement dependency is missing.

    def step(action, *options, output=None):
        cmd = [sys.executable, "-u", Path(scaling.__file__), action, *options, "--root", args.root]
        subprocess.run(cmd, check=True, stdout=output)

    link = ["--incremental-link"] if incremental else []
    if not args.prepared:
        paths = ["--worktrees-root", args.worktrees_root] if args.worktrees_root else []
        step("prepare", args.project, "--count", str(max(widths)), *paths, *(["--copies"] if copies else []))
        if not changes:
            step("prime", "--count", str(max(widths)), "--batch", str(args.batch), *modes, *link)
    else:
        info, _, _, trees = scaling.load(args.root, scaling.environment(args.root))
        if info["project"] != args.project or len(trees) < max(widths):
            raise ValueError("prepared worktrees do not match the requested matrix")

    suffix = f"-{args.control}" if args.control else ""
    results = args.root / f"results-{args.first_edit}{suffix}"
    results.mkdir()
    files = []
    first = args.first_edit
    for width in widths:
        if changes and (not args.prepared or files):
            # Start each width from warm ordinary rustc placement. An earlier
            # width can leave both a grouping hint and a different last edit.
            warm = ["--count", str(width), "--batch", str(args.batch)]
            if pool and not files:
                # Record a single donor during the first warm-up. Prime
                # later widths with ordinary placement everywhere, including
                # the donor. They can still consult that initial publication.
                step("prime", *warm, "--modes", *controls)
                step("prime", "--count", "1", "--modes", "session", "--cgu-groups", "pool", *link)
                if width > 1:
                    step("prime", *warm, "--start", "1", "--modes", "session", *link)
            else:
                step("prime", *warm, *modes, *profile, *link)
        path = results / f"warm-{width}.jsonl"
        with path.open("xb") as out:
            step("run", "--count", str(width), "--rounds", str(args.rounds),
                 "--first-edit", str(first), *(["--cpu-profile"] if windows else []),
                 *(["--linux-cgroup"] if cgroup else []),
                 *(["--link-jobs", str(links)] if links is not None else []),
                 *(["--edit-pattern", pattern] if pattern != "single" else []),
                 *(["--cgu-groups", groups] if groups else []),
                 *(["--mold"] if mold else []),
                 *(["--lld-jobs", str(lld_jobs)] if lld_jobs else []),
                 *(["--timeline"] if args.timeline else []),
                 *(["--disk-profile"] if args.disk_profile else []), *modes, *profile, *changes, *link, output=out)
        for row in scaling.summaries(path):
            scaling.oss.emit(**row)
        files.append(path)
        first += args.rounds + 1
    if windows:
        (results / "comparison.html").write_text(render(files, control=args.control), encoding="utf-8")
    with (results / "storage.jsonl").open("xb") as out:
        step("storage", "--count", str(max(widths)), *modes,
             *(["--checkpoints"] if args.study == "rotation" else []), output=out)
    print(f"Verified results in {results}", file=sys.stderr)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", choices=scaling.oss.PROJECTS)
    parser.add_argument("--root", type=Path, required=True, help="new scratch directory")
    parser.add_argument("--worktrees-root", type=Path, help="optional short parent for new worktrees")
    parser.add_argument("--copies", action="store_true", help="prepare independent local Git clones")
    parser.add_argument("--linux-cgroup", action="store_true", help="measure CPU and charged memory via systemd")
    parser.add_argument("--link-jobs", type=int, help="override the session link limit for timed waves")
    parser.add_argument("--cgu-groups", choices=("keep", "adapt", "focus", "caller"),
                        help="use the experimental rustc to stabilize codegen unit placement")
    linker = parser.add_mutually_exclusive_group()
    linker.add_argument("--mold", action="store_true", help="link Linux session tests with mold")
    linker.add_argument("--lld-jobs", type=int, help="limit LLD threads per session link")
    parser.add_argument("--edit-pattern", choices=scaling.rotating.PATTERNS, default="single",
                        help="vary Cargo edits without changing compilers")
    parser.add_argument("--widths", nargs="+", type=int, default=[3, 5, 10])
    parser.add_argument("--batch", type=int, default=3, help="parallelism during priming only")
    parser.add_argument("--rounds", type=int, default=6)
    parser.add_argument("--first-edit", type=int, default=1)
    parser.add_argument("--study", choices=("local", "checkpoint", "module", "mixed", "pool", "delta", "feedback",
                                            "function64", "feedback64", "retained", "rotation", "slots"),
                        default="local", help="rotation needs --development, retained and slots need --bitcode")
    parser.add_argument("--control", choices=("cargo", "sccache"),
                        help="compare Skyforge with just one control (default: both)")
    parser.add_argument("--incremental-link", action="store_true",
                        help="measure experimental MSVC linking in the Skyforge arm only")
    parser.add_argument("--timeline", action="store_true", help="include detailed Windows resource samples")
    parser.add_argument("--disk-profile", action="store_true", help="include Windows drive counters in the timeline")
    parser.add_argument("--input-io", action="store_true", help="count guarded object operations with retained inputs")
    parser.add_argument("--prepared", action="store_true",
                        help="use already primed targets with an unused edit range")
    options = parser.parse_args()
    options.root = options.root.resolve()
    bench(options)

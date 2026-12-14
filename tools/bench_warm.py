"""Reproduce the synchronized --no-run worktree comparison end to end."""
import argparse
from pathlib import Path
import shutil
import subprocess
import sys

from render_scaling import render
import scaling


def bench(args):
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
    if not shutil.which("sccache"):
        raise RuntimeError("sccache is required for the three-way comparison")
    windows = sys.platform == "win32"
    if args.incremental_link and not windows:
        raise ValueError("this linker trial needs Windows MSVC")
    if windows:
        import psutil  # Fail before priming if the measurement dependency is missing.

    def step(action, *options, output=None):
        cmd = [sys.executable, "-u", Path(scaling.__file__), action, *options, "--root", args.root]
        subprocess.run(cmd, check=True, stdout=output)

    if not args.prepared:
        paths = ["--worktrees-root", args.worktrees_root] if args.worktrees_root else []
        step("prepare", args.project, "--count", str(max(widths)), *paths)
        step("prime", "--count", str(max(widths)), "--batch", str(args.batch),
             *(["--incremental-link"] if args.incremental_link else []))
    else:
        info, _, _, trees = scaling.load(args.root, scaling.environment(args.root))
        if info["project"] != args.project or len(trees) < max(widths):
            raise ValueError("prepared worktrees do not match the requested matrix")

    results = args.root / f"results-{args.first_edit}"
    results.mkdir()
    files = []
    first = args.first_edit
    for width in widths:
        path = results / f"warm-{width}.jsonl"
        with path.open("xb") as out:
            step("run", "--count", str(width), "--rounds", str(args.rounds),
                 "--first-edit", str(first), *(["--cpu-profile"] if windows else []),
                 *(["--incremental-link"] if args.incremental_link else []), output=out)
        for row in scaling.summaries(path):
            scaling.oss.emit(**row)
        files.append(path)
        first += args.rounds + 1
    if windows:
        (results / "comparison.html").write_text(render(files), encoding="utf-8")
    with (results / "storage.jsonl").open("xb") as out:
        step("storage", "--count", str(max(widths)), output=out)
    print(f"Verified results in {results}", file=sys.stderr)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", choices=scaling.oss.PROJECTS)
    parser.add_argument("--root", type=Path, required=True, help="new scratch directory")
    parser.add_argument("--worktrees-root", type=Path, help="optional short parent for new worktrees")
    parser.add_argument("--widths", nargs="+", type=int, default=[3, 5, 10])
    parser.add_argument("--batch", type=int, default=3, help="parallelism during priming only")
    parser.add_argument("--rounds", type=int, default=6)
    parser.add_argument("--first-edit", type=int, default=1)
    parser.add_argument("--incremental-link", action="store_true",
                        help="measure experimental MSVC linking in the Skyforge arm only")
    parser.add_argument("--prepared", action="store_true",
                        help="use already primed targets with an unused edit range")
    options = parser.parse_args()
    options.root = options.root.resolve()
    bench(options)

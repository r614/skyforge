"""Measure launcher cost and estimate the most a single optimization could save."""
import argparse
import json
from pathlib import Path
import shutil
from statistics import median
import subprocess
from time import perf_counter_ns


def probe(rounds):
    for name in ("cargo", "rustc"):
        exe = shutil.which(name)
        if not exe:
            raise SystemExit(f"missing {name}")
        for trial in range(-1, rounds):
            start = perf_counter_ns()
            with subprocess.Popen([exe, "-V"], stdout=subprocess.PIPE) as process:
                created = perf_counter_ns()
                version = process.communicate()[0].decode().strip()
                if process.returncode:
                    raise SystemExit(process.returncode)
            print(json.dumps(dict(tool=name, version=version, trial=trial,
                                  spawn_us=(created - start) // 1000,
                                  wall_us=(perf_counter_ns() - start) // 1000)))


def summarize(file):
    # For each hypothetical shortcut, subtract its interval from *each*
    # checkout before taking the maximum. The slowest checkout can change.
    groups = {}
    for line in file.read_text(encoding="utf-8-sig").splitlines():
        row = json.loads(line)
        if row.get("trial", -1) >= 0:
            groups.setdefault((row["project"], row["mode"]), []).append(row)
    for (project, mode), rows in groups.items():
        wall = median(r["wall_us"] for r in rows)
        summary = dict(project=project, mode=mode, trials=len(rows), wall_ms=wall / 1000,
                       cpu_ms=median(r["tree_cpu_us"] for r in rows) / 1000)
        if "peak_job_commit_bytes" in rows[0]:
            summary["commit_mib"] = round(median(r["peak_job_commit_bytes"] for r in rows) / 2**20, 1)
        if mode == "cargo":
            for stage, remaining in [
                ("startup", lambda t, e: t - e["compile"]),
                ("build", lambda t, e: t - (e["run"] - e["compile"])),
                ("test", lambda t, e: e["run"]),
            ]:
                residual = median(max(remaining(t, e)
                                      for t, e in zip(r["agent_us"], r["events_us"], strict=True))
                                  for r in rows)
                summary["without_" + stage + "_ms"] = residual / 1000
        print(json.dumps(summary))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("results", nargs="*", type=Path)
    parser.add_argument("--probe", type=int, help="number of version probe pairs")
    args = parser.parse_args()
    if args.probe:
        probe(args.probe)
    for file in args.results:
        summarize(file)

"""Measure launcher cost and estimate the most a single optimization could save."""
import argparse
import json
import math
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
    expected = {}
    for line in file.read_text(encoding="utf-8-sig").splitlines():
        row = json.loads(line)
        if "modes" in row and "rounds" in row:
            expected[row["project"], row["agents"]] = row
        if row.get("trial", -1) >= 0 or row.get("scenario") == "open":
            key = row["project"], row["agents"], row.get("scenario"), row["mode"]
            groups.setdefault(key, []).append(row)
    if any(key[2] for key in groups):
        for (project, agents), header in expected.items():
            for mode in header["modes"]:
                for scenario in ("open", "edit", "unchanged"):
                    rows = groups.get((project, agents, scenario, mode), [])
                    trials = [-2] if scenario == "open" else list(range(header["rounds"]))
                    if [r["trial"] for r in rows] != trials:
                        raise ValueError(f"incomplete {project} {scenario} {mode} data")
    for (project, agents, scenario, mode), rows in groups.items():
        wall = median(r["wall_us"] for r in rows)
        summary = dict(project=project, agents=agents, mode=mode, trials=len(rows), wall_ms=wall / 1000)
        if "tree_cpu_us" in rows[0]:
            summary["cpu_ms"] = median(r["tree_cpu_us"] for r in rows) / 1000
        if scenario:
            summary["scenario"] = scenario
            baseline = groups.get((project, agents, scenario, "cargo"))
            if baseline:
                summary["speedup"] = round(median(r["wall_us"] for r in baseline) / wall, 3)
            latencies = sorted(t for r in rows for t in r["agent_us"])
            for q in (50, 95, 99):
                summary[f"p{q}_ms"] = latencies[math.ceil(q * len(latencies) / 100) - 1] / 1000
            for metric in ("sampled_peak_private", "sampled_peak_ws", "retained_private",
                           "retained_ws", "read", "write"):
                key = metric + "_bytes"
                if key in rows[0]:
                    summary[metric + "_mib"] = round(median(r[key] for r in rows) / 2**20, 1)
            events = [s for r in rows for s in r.get("session", [])]
            if events:
                for key in ("prepare", "build", "test"):
                    summary[key + "_ms"] = median(s[key + "_us"] for s in events) / 1000
                for key in ("graph_hit", "spawned", "reused", "fallback", "runtime_imported"):
                    if key in events[0]:
                        summary[key] = sum(s[key] for s in events)
        if "peak_job_commit_bytes" in rows[0]:
            summary["commit_mib"] = round(median(r["peak_job_commit_bytes"] for r in rows) / 2**20, 1)
        if mode == "cargo" and scenario in (None, "edit"):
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

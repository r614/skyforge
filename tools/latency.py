"""Summarize benchmark waves or measure launcher cost."""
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
    if any(key[2] for key in groups) or any("repeats" in h for h in expected.values()):
        for (project, agents), header in expected.items():
            trial_ids = list(range(header["rounds"]))
            cases = {"open": [-2], "edit": trial_ids, "unchanged": trial_ids}
            if "repeats" in header:
                starts = list(range(header["repeats"]))
                trial_ids = list(range(header["rounds"] * header["repeats"]))
                cases = {"cold": starts, "new": starts, "edit": trial_ids, "unchanged": trial_ids}
            for mode in header["modes"]:
                for scenario, trials in cases.items():
                    count = header["cold"] if scenario == "cold" else agents
                    rows = groups.get((project, count, scenario, mode), [])
                    if [r["trial"] for r in rows] != trials:
                        raise ValueError(f"incomplete {project} {scenario} {mode} data")
    for (project, agents, scenario, mode), rows in groups.items():
        wall = median(r["wall_us"] for r in rows)
        summary = dict(project=project, agents=agents, mode=mode, trials=len(rows), wall_ms=wall / 1000)
        if rows[0].get("no_run"):
            summary["no_run"] = True
        if "profile" in rows[0]:
            summary["profile"] = rows[0]["profile"]
            if rows[0].get("no_run"):
                summary["tests_passed"] = rows[0]["tests_passed"]
            else:
                summary["tests"] = rows[0]["test_count"]
                summary["test_body_ms"] = median(
                    max(e["result"] - e["harness"] for e in r["events_us"]) for r in rows) / 1000
        if "sccache" in rows[0]:
            summary["sccache"] = {k: sum(r["sccache"][k] for r in rows)
                                  for k in rows[0]["sccache"]}
        if "tree_cpu_us" in rows[0]:
            summary["cpu_ms"] = median(r["tree_cpu_us"] for r in rows) / 1000
        if "observed_cpu_us" in rows[0]:
            labels = {k for row in rows for k in row["observed_cpu_us"]}
            observed = {name: median(r["observed_cpu_us"].get(name, 0)
                                      for r in rows) / 1000 for name in labels}
            summary["observed_cpu_ms"] = dict(sorted(observed.items(),
                                                    key=lambda p: (-p[1], p[0])))
            summary["observed_cpu_fraction"] = sum(sum(r["observed_cpu_us"].values())
                                                   for r in rows) / sum(r["tree_cpu_us"] for r in rows)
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
                    if key == "test" and rows[0].get("no_run"):
                        continue
                    summary[key + "_ms"] = median(s[key + "_us"] for s in events) / 1000
                for key in ("graph_hit", "spawned", "reused", "fallback", "runtime_imported",
                            "registry_candidates", "registry_hits", "registry_stores",
                            "registry_waits", "cache_paths", "cgu_runs", "cgu_seeds",
                            "cgu_stores", "cgu_busy", "cgu_objects", "cgu_reused"):
                    if key in events[0]:
                        summary[key] = sum(s[key] for s in events)
        if "peak_job_commit_bytes" in rows[0]:
            summary["commit_mib"] = round(median(r["peak_job_commit_bytes"] for r in rows) / 2**20, 1)
        if mode == "cargo" and scenario in (None, "edit") and not rows[0].get("no_run"):
            for stage, remaining in [
                ("startup", lambda t, e: t - e["compile"]),
                ("build", lambda t, e: t - (e["run"] - e["compile"])),
                ("test", lambda t, e: e["run"]),
            ]:
                residual = median(max(remaining(t, e)
                                      for t, e in zip(r["agent_us"], r["events_us"], strict=True))
                                  for r in rows)
                summary["without_" + stage + "_ms"] = residual / 1000
        yield summary


def comparison(rows):
    """Print the measured phases in execution order, including host-specific counters."""
    groups = {}
    for row in rows:
        if "profile" not in row:
            raise ValueError("--table expects results from tools/compare.py")
        groups.setdefault((row["project"], row["profile"], row.get("no_run", False)), []).append(row)
    for (project, profile, no_run), results in groups.items():
        scope = " --no-run" if no_run else ""
        print(f"### {project} ({profile}{scope})\n")
        print("| Wave | Copies | Mode | Trials | Wall s | CPU s | Peak private MiB | Registry hits | sccache hits / misses |")
        print("| --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: |")
        order = list(dict.fromkeys(row["mode"] for row in results))
        results.sort(key=lambda r: order.index(r["mode"]))
        for scenario in ("cold", "new", "edit", "unchanged"):
            for row in results:
                if row["scenario"] != scenario:
                    continue
                cpu = f"{row['cpu_ms'] / 1000:.2f}" if "cpu_ms" in row else "-"
                peak = row.get("sampled_peak_private_mib", "-")
                stats = row.get("sccache")
                hits = row.get("registry_hits", "-")
                cache = f"{stats['cache_hits']} / {stats['cache_misses']}" if stats else "-"
                print(f"| {scenario} | {row['agents']} | {row['mode']} | {row['trials']} | "
                      f"{row['wall_ms'] / 1000:.3f} | {cpu} | {peak} | {hits} | {cache} |")
        print()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("results", nargs="*", type=Path)
    parser.add_argument("--probe", type=int, help="number of version probe pairs")
    parser.add_argument("--table", action="store_true", help="format compare.py results as Markdown")
    args = parser.parse_args()
    if args.probe:
        probe(args.probe)
    for file in args.results:
        if args.table:
            comparison(summarize(file))
        else:
            for summary in summarize(file):
                print(json.dumps(summary))

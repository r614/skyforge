"""Attribute compiler time between ordered markers in a Windows --phase-profile run."""
import argparse
import json
from pathlib import Path
import re
from statistics import median


MARKS = ("parsed", "expanded", "analyzed", "submitted", "finishing", "finished", "released",
         "joined", "anchored", "indexed", "finalized", "admitted", "prepared", "linked")
FIELDS = ("us", "user", "kernel", "thread", "core", "local_user", "local_kernel",
          "private", "resident", "faults")
PREFIX = "skyforge: phase "
COUNTERS = re.compile(" ".join(f"{name}=([0-9]+)" for name in FIELDS))
TASK_FIELDS = ("thread", "units", "start", "end", "user", "kernel")
TASK_PREFIX = "skyforge: task "
TASK_COUNTERS = re.compile(" ".join(f"{name}=([0-9]+)" for name in TASK_FIELDS))
TASKS = ("select", "optimize", "materialize")


def parse(output):
    profile = {}
    for line in output.splitlines():
        if not line.startswith(PREFIX):
            continue
        stage, _, values = line[len(PREFIX):].partition(" ")
        match = COUNTERS.fullmatch(values)
        if not match or stage in profile:
            raise ValueError(f"invalid or duplicate compiler phase {stage}")
        profile[stage] = dict(zip(FIELDS, map(int, match.groups())))
    check([profile], 1)
    return profile


def check(profiles, count):
    if len(profiles) != count:
        raise ValueError("missing compiler profiles")
    for profile in profiles:
        if tuple(profile) != MARKS:
            raise ValueError(f"unexpected compiler boundaries {tuple(profile)}")
        previous = None
        for row in profile.values():
            if (row.keys() != set(FIELDS)
                    or any(type(v) is not int or v < 0 for v in row.values())):
                raise ValueError("invalid phase data")
            if previous:
                keys = ["us", "user", "kernel"]
                if row["thread"] == previous["thread"]:
                    keys.extend(("local_user", "local_kernel"))
                if any(row[k] < previous[k] for k in keys):
                    raise ValueError("compiler clock moved backwards")
            previous = row


def parse_tasks(output):
    tasks = []
    for line in output.splitlines():
        if line.startswith(TASK_PREFIX):
            kind, _, values = line[len(TASK_PREFIX):].partition(" ")
            match = TASK_COUNTERS.fullmatch(values)
            if kind not in TASKS or not match:
                raise ValueError(f"invalid backend task {kind}")
            tasks.append(dict(zip(TASK_FIELDS, map(int, match.groups())), kind=kind))
    return tasks


def check_tasks(wave):
    groups = wave["backend_tasks"]
    profiles = wave["compiler_phases"]
    batches = wave["object_batches"]
    if any(len(x) != len(profiles) for x in (groups, batches)):
        raise ValueError("missing backend profiles")
    for tasks, marks, batch in zip(groups, profiles, batches):
        last = {}
        units = dict.fromkeys(TASKS, 0)
        for t in tasks:
            if (set(t) != set(TASK_FIELDS) | {"kind"} or t["kind"] not in TASKS
                    or any(type(t[k]) is not int or t[k] < 0 for k in TASK_FIELDS)
                    or not t["units"] or t["end"] < t["start"]
                    or t["start"] < last.get(t["thread"], marks["parsed"]["us"])
                    or t["end"] > marks["joined"]["us"]):
                raise ValueError("invalid backend task interval")
            last[t["thread"]] = t["end"]
            units[t["kind"]] += t["units"]
        if batch and (units["materialize"] != batch["batched_cgus"]
                      or units["select"] != units["materialize"] + units["optimize"]):
            raise ValueError("inconsistent ThinLTO task counts")


def backend(rows):
    """Task CPU is for calling threads. Wall spans may overlap across workers.

    Unit and span medians are per compiler. CPU medians are per wave.
    Totals cover the same edits as the copy counters in scaling.py.
    """
    if not all(r.get("backend_tasks") and all(r.get("object_batches", [])) for r in rows):
        raise ValueError("expected --phase-profile with active object batching on every edit")
    for kind in TASKS:
        cpu, kernel, spans, counts = [], [], [], []
        for r in rows:
            total = system = 0
            for group in r["backend_tasks"]:
                tasks = [t for t in group if t["kind"] == kind]
                total += sum(t["user"] + t["kernel"] for t in tasks)
                system += sum(t["kernel"] for t in tasks)
                counts.append(sum(t["units"] for t in tasks))
                spans.append(max(t["end"] for t in tasks) - min(t["start"] for t in tasks) if tasks else 0)
            cpu.append(total)
            kernel.append(system)
        yield dict(kind=kind, units=median(counts), compiler_span_s=median(spans)/1e6,
                   caller_s=median(cpu)/1e6, kernel_s=median(kernel)/1e6,
                   total_units=sum(counts), total_caller_s=sum(cpu)/1e6, total_kernel_s=sum(kernel)/1e6)


def intervals(rows):
    """Each snapshot is local to one compiler. Only CPU is additive across processes."""
    for left, right in zip(MARKS, MARKS[1:]):
        times, users, kernels, callers, private, faults = [], [], [], [], [], []
        for wave in rows:
            spans = [(p[left], p[right]) for p in wave["compiler_phases"]]
            times.extend((b["us"] - a["us"]) / 1e6 for a, b in spans)
            users.append(sum(b["user"] - a["user"] for a, b in spans))
            kernels.append(sum(b["kernel"] - a["kernel"] for a, b in spans))
            if all(a["thread"] == b["thread"] for a, b in spans):
                callers.append(sum(b[k] - a[k] for a, b in spans
                                   for k in ("local_user", "local_kernel")))
            private.extend(b["private"] / 2**20 for _, b in spans)
            faults.append(sum((b["faults"] - a["faults"]) % 2**32 for a, b in spans))
        same_thread = len(callers) == len(rows)
        yield dict(start=left, end=right, compiler_wall_s=median(times),
                   cpu_s=median(u + k for u, k in zip(users, kernels))/1e6, kernel_s=median(kernels)/1e6,
                   caller_s=median(callers)/1e6 if same_thread else None,
                   total_cpu_s=(sum(users) + sum(kernels))/1e6, total_kernel_s=sum(kernels)/1e6,
                   total_caller_s=sum(callers)/1e6 if same_thread else None,
                   end_private_mib=median(private), faults=median(faults))


def report(path, *, tasks=False):
    import scaling
    list(scaling.summaries(path))
    info, *rows = map(json.loads, path.read_text("utf-8-sig").splitlines())
    edits = [r for r in rows if r["mode"] == "session" and r["scenario"] == "edit"]
    if not edits or not all("compiler_phases" in r for r in edits):
        raise ValueError("expected a run with --phase-profile")
    for result in (backend(edits) if tasks else intervals(edits)):
        yield dict(worktrees=info["agents"], waves=len(edits), **result)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path)
    parser.add_argument("--backend", action="store_true", help="attribute ThinLTO selection, optimization and copies")
    args = parser.parse_args()
    for item in report(args.path, tasks=args.backend):
        print(json.dumps(item))

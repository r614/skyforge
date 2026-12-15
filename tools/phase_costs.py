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


def intervals(rows):
    """Each snapshot is local to one compiler. Only CPU is additive across processes."""
    for left, right in zip(MARKS, MARKS[1:]):
        times, users, kernels, callers, private, faults = [], [], [], [], [], []
        for wave in rows:
            spans = [(p[left], p[right]) for p in wave["compiler_phases"]]
            times.extend((b["us"] - a["us"]) / 1e6 for a, b in spans)
            users.append(sum(b["user"] - a["user"] for a, b in spans) / 1e6)
            kernels.append(sum(b["kernel"] - a["kernel"] for a, b in spans) / 1e6)
            if all(a["thread"] == b["thread"] for a, b in spans):
                callers.append(sum(b[k] - a[k] for a, b in spans
                                   for k in ("local_user", "local_kernel")) / 1e6)
            private.extend(b["private"] / 2**20 for _, b in spans)
            faults.append(sum((b["faults"] - a["faults"]) % 2**32 for a, b in spans))
        yield dict(start=left, end=right, compiler_wall_s=median(times),
                   cpu_s=median(u + k for u, k in zip(users, kernels)), kernel_s=median(kernels),
                   caller_s=median(callers) if len(callers) == len(rows) else None,
                   end_private_mib=median(private), faults=median(faults))


def report(path):
    import scaling
    list(scaling.summaries(path))
    info, *rows = map(json.loads, path.read_text("utf-8-sig").splitlines())
    edits = [r for r in rows if r["mode"] == "session" and r["scenario"] == "edit"]
    if not edits or not all("compiler_phases" in r for r in edits):
        raise ValueError("expected a run with --phase-profile")
    for result in intervals(edits):
        yield dict(worktrees=info["agents"], waves=len(edits), **result)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path)
    for item in report(parser.parse_args().path):
        print(json.dumps(item))

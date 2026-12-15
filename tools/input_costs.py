"""Report measured hashes, copies and hard links for staged native objects.

Counts cover the instrumented Windows compiler paths only. Bytes are logical
operation sizes. A hard link contributes no bytes to the copy counter.
"""
import argparse
import json
from pathlib import Path
import re


FIELDS = ("hashed_objects", "hashed_bytes", "copied_objects", "copied_bytes", "object_links", "alias_links")
OPERATIONS = {"object", "object_link", "source_open", "source_metadata", "hash",
              "alias_open", "alias_link", "link_check", "bitcode_open"}
SPAN = re.compile(r"skyforge: file ([a-z_]+) thread=([0-9]+) start=([0-9]+) end=([0-9]+)")


def waits(output):
    entries = []
    for line in output.splitlines():
        if line.startswith("skyforge: file "):
            match = SPAN.fullmatch(line)
            if not match:
                raise ValueError("invalid input span")
            entries.append(dict(op=match[1], thread=int(match[2]), start=int(match[3]), end=int(match[4])))
    if re.findall(r"^skyforge: measurements slow_files=([0-9]+)\r?$", output, re.M) != [str(len(entries))]:
        raise ValueError("missing or incomplete file trace")
    return entries


def check_waits(row, count):
    groups = row.get("input_waits")
    phases = row.get("compiler_phases")
    if any(not isinstance(series, list) or len(series) != count for series in (groups, phases)):
        raise ValueError("missing per-compiler file traces")
    for events, phase in zip(groups, phases):
        if not isinstance(events, list):
            raise ValueError("expected a file trace")
        for s in events:
            if (not isinstance(s, dict) or set(s) != {"op", "thread", "start", "end"}
                    or not isinstance(s["op"], str) or s["op"] not in OPERATIONS
                    or any(type(s[key]) is not int for key in ("thread", "start", "end"))
                    or s["thread"] <= 0 or s["end"] - s["start"] < 50_000
                    or not phase["parsed"]["us"] <= s["start"] <= s["end"] <= phase["linked"]["us"]):
                raise ValueError("file span outside the compiler trace")


def check(row, count):
    """Check each compiler separately so another compiler cannot mask a missing operation."""
    costs = row.get("input_costs")
    batches = row.get("object_batches", [None] * count)
    if any(not isinstance(group, list) or len(group) != count for group in (costs, batches)):
        raise ValueError("missing per-compiler object measurements")
    for cost, batch in zip(costs, batches):
        if (not isinstance(cost, dict) or cost.keys() != set(FIELDS)
                or any(type(v) is not int or v < 0 for v in cost.values())
                or (cost["hashed_bytes"] and not cost["hashed_objects"])
                or (cost["copied_bytes"] and not cost["copied_objects"])):
            raise ValueError("invalid staged object measurements")
        if batch is None:
            continue
        if not isinstance(batch, dict):
            raise ValueError("invalid object batch")
        counts = [batch.get(k, 0) for k in ("new_aliases", "retained_objects", "equal_aliases")]
        new, retained, equal = counts
        if (any(type(n) is not int or n < 0 for n in counts)
                or new > cost["alias_links"] or retained + equal > cost["hashed_objects"]):
            raise ValueError("retained objects exceed measured hashes or links")


def wave(row, count):
    """A single wave can contain both full saves and deferrals."""
    check(row, count)
    steps = row.get("checkpoint_steps")
    if "checkpoint_steps" in row and (not isinstance(steps, list) or len(steps) != count
                                      or any(type(s) is not int or s < 0 for s in steps)):
        raise ValueError("invalid checkpoint steps")
    groups = {}
    for i, cost in enumerate(row["input_costs"]):
        kind = "unreported" if steps is None else "deferred" if steps[i] else "full"
        group = groups.setdefault(kind, dict.fromkeys(("compilers", *FIELDS), 0))
        group["compilers"] += 1
        for field in FIELDS:
            group[field] += cost[field]
    for kind, totals in groups.items():
        yield dict(checkpoint=kind, **totals)


def report(path):
    import scaling
    list(scaling.summaries(path))
    with path.open(encoding="utf-8-sig") as stream:
        info, *rows = map(json.loads, stream)
    builds = [r for r in rows if r["mode"] == "session" and r["scenario"] in ("open", "edit")]
    if not builds or not all("input_costs" in r for r in builds):
        raise ValueError(f"missing staged object measurements in {path}")
    for row in builds:
        for totals in wave(row, info["agents"]):
            yield dict(source=str(path), worktrees=info["agents"], scenario=row["scenario"],
                       trial=row["trial"], edit=row["edit"], **totals)
        # A single object can include opening, hashing and linking. Emit
        # overlapping spans separately, never sum them as elapsed time.
        for i, events in enumerate(row.get("input_waits", [])):
            for span in events:
                yield dict(source=str(path), trial=row["trial"], edit=row["edit"], compiler=i,
                           duration_us=span["end"] - span["start"], **span)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", type=Path, nargs="+", help="verified scaling.py JSONL runs")
    for path in parser.parse_args().paths:
        for result in report(path):
            print(json.dumps(result))

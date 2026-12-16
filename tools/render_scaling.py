"""Turn verified scaling.py runs into a self-contained, offline comparison."""
import argparse
import json
from pathlib import Path
from statistics import median

import scaling


def resource_points(row):
    """Keep the measured time, Job CPU and child memory on their original clocks."""
    points = [[p[k] for k in ("us", "tree_cpu_us", "private_bytes", "ws_bytes")]
              for p in row.get("timeline", ())]
    if (any(not isinstance(v, int) or v < 0 for p in points for v in p)
            or any(b[0] <= a[0] or b[1] < a[1] for a, b in zip(points, points[1:]))):
        raise ValueError("invalid resource timeline")
    return points if len(points) > 1 else None


def low_cpu_intervals(points):
    """Find sustained low use across a whole Job. Keep every sample in the totals."""
    if not points:
        return []
    intervals = []
    first = None
    for a, b in zip(points, points[1:]):
        # Samples are normally 250 ms apart. Never bridge a long sampling
        # gap, or call a half-loaded machine quiet on a many-core host.
        if 2 * (b[1] - a[1]) < b[0] - a[0] <= 750_000:
            if first is None:
                first = a
        else:
            if first is not None and a[0] - first[0] >= 2_000_000:
                intervals.append([first[0], a[0], a[1] - first[1]])
            first = None
    end = points[-1]
    if first is not None and end[0] - first[0] >= 2_000_000:
        intervals.append([first[0], end[0], end[1] - first[1]])
    return intervals


def llvm_decisions(row, count):
    layouts = row.get("layouts", ())
    if len(layouts) != count or any(not item or "lto_copy" not in item for item in layouts):
        return None
    return {name: sum(item.get(name, 0) for item in layouts)
            for name in ("lto_optimize", "lto_copy", "focused_module", "colocated_inputs")}


def process_windows(row, count):
    """Show lifetimes only for waves with a complete compiler and linker observation."""
    spans = row.get("process_spans_us", ())
    compilers, linkers = [], []
    for label, start, end, _ in spans:
        # On entry Cargo can also ask rustc to describe a dummy crate.
        if label.startswith("rustc/") and label not in ("rustc/probe", "rustc/___"):
            group = compilers
        elif label in ("link", "lld-link", "rust-lld"):
            group = linkers
        else:
            continue
        if not (0 <= start < end):
            return None
        group.append((start / 1e6, end / 1e6))
    if len(compilers) != count or len(linkers) != count:
        return None
    return [sorted(compilers), sorted(linkers)]


def compiler_detail(row):
    """Aggregate measured intervals independently of the backend's reuse decisions."""
    phases = row["compiler_phases"]
    result = dict(frontend_s=sum(p["analyzed"][k] - p["parsed"][k] for p in phases
                                 for k in ("user", "kernel")) / 1e6,
                  deferred=sum(step > 0 for step in row["checkpoint_steps"]),
                  bitcode=sum(p["borrowed_bitcode"] for p in row["bitcode_inputs"]))
    batches = row["object_batches"]
    if all(b and "retained_objects" in b for b in batches):
        result["existing"] = sum(b["retained_objects"] - b["new_aliases"] for b in batches)
    if "recycle_inputs" in row:
        for key in ("recycled_objects", "recycled_bitcode", "recycle_moved"):
            result[key] = sum(p[key] for p in row["recycle_inputs"])
    spans = []
    for group in row.get("backend_tasks", []):
        tasks = [t for t in group if t["kind"] == "materialize"]
        if tasks:
            spans.append(max(t["end"] for t in tasks) - min(t["start"] for t in tasks))
    if len(spans) == len(phases):
        result["object_ms"] = median(spans) / 1000
    if "input_costs" in row:
        costs = row["input_costs"]
        result.update(copies=sum(c["copied_objects"] for c in costs),
                      copy_bytes=sum(c["copied_bytes"] for c in costs),
                      hash_bytes=sum(c["hashed_bytes"] for c in costs),
                      links=sum(c["object_links"] + c["alias_links"] for c in costs))
    return result


def comparison_settings(info, path):
    """Match a whole benchmark configuration before assigning a display label."""
    options = info.get("session_options", {}).copy()
    if options.get("SKYFORGE_INPUT_IO") == "1":
        del options["SKYFORGE_INPUT_IO"]
    incremental = options.pop("SKYFORGE_MSVC_INCREMENTAL", None)
    pattern = info.get("edit_pattern", "single")
    units = info.get("codegen_units")
    feedback = options == {"SKYFORGE_CGU_GROUPS": "feedback"}
    checkpoint = {"SKYFORGE_GRAPH_WRITES": "checkpoint", "SKYFORGE_BATCH_CGU": "overlap"}
    if incremental:
        checkpoint.update(SKYFORGE_BATCH_CGU="fused", SKYFORGE_OBJECT_STAGE="digest")
    # Keep these exact. Other checkpoint intervals, diagnostics or compiler
    # limits would change the measurements under the same report label.
    shared = dict(SKYFORGE_GRAPH_WRITES="checkpoint", SKYFORGE_CHECKPOINT_INTERVAL="6",
                  SKYFORGE_BORROW_BITCODE="1", SKYFORGE_PHASE_PROFILE="1",
                  SKYFORGE_RELEASE_GRAPH="early", SKYFORGE_COMPACT_RESOLVER="1",
                  SKYFORGE_METADATA_VIEW="read")
    retained = dict(shared, SKYFORGE_OBJECT_STAGE="digest", SKYFORGE_BATCH_CGU="retain")
    rotation = dict(retained, SKYFORGE_GRAPH_READ="read", SKYFORGE_QUERY_VIEW="read",
                    SKYFORGE_SYSROOT_VIEW="read", SKYFORGE_RECYCLE_INPUTS="1",
                    SKYFORGE_STREAM_DRIVER="1", SKYFORGE_BATCH_DRIVER="1")
    slots = dict(shared, SKYFORGE_OBJECT_STAGE="journal", SKYFORGE_BATCH_CGU="slots",
                 SKYFORGE_CGU_GROUPS="pool")
    if pattern == "single" and units is None and not options:
        study = "local"
    elif info["project"] == "cargo" and pattern == "single" and units is None and options == checkpoint:
        study = "checkpoint"
    elif (info["project"] == "cargo" and pattern == "single" and units is None
          and incremental == "force" and options == retained):
        study = "retained"
    elif (info["project"] == "cargo" and pattern == "single" and units is None
          and incremental == "force" and options == rotation):
        study = "rotation"
    elif (info["project"] == "cargo" and pattern == "module" and units is None
          and incremental == "force" and options == slots):
        study = "slots"
        feedback = True
    elif (info["project"] == "cargo" and pattern == "module" and units is None
          and incremental == "force"
          and options == {"SKYFORGE_CGU_GROUPS": "pool", "SKYFORGE_OBJECT_STAGE": "delta"}):
        study = "delta"
        feedback = True
    elif (info["project"] == "cargo" and pattern == "module" and units is None
          and options == {"SKYFORGE_CGU_GROUPS": "pool"}):
        study = "pool"
        feedback = True
    elif (info["project"] == "cargo" and pattern in ("module", "mixed") and units is None
          and (feedback or options == {"SKYFORGE_CGU_GROUPS": "caller"})):
        study = pattern
    elif info["project"] == "cargo" and pattern == "single" and feedback and units in (None, 64):
        study = "feedback64" if units == 64 else "feedback"
    elif (info["project"] == "cargo" and pattern == "single" and units == 64
          and options == {"SKYFORGE_CGU_ISOLATION": "one"}):
        study = "function64"
    else:
        raise ValueError(f"unknown comparison settings in {path}")
    if ("SKYFORGE_INPUT_IO" in info.get("session_options", {}) and study not in ("retained", "rotation", "slots")):
        raise ValueError(f"unexpected input counters in {path}")
    if (incremental not in (None, "force") or info.get("diagnostics")
            or info.get("host_opt_level") is not None or info.get("lto_off")):
        raise ValueError(f"unsupported compiler settings in {path}")
    return study, feedback, incremental


def compact(path, *, control=None):
    if control not in (None, "cargo", "sccache"):
        raise ValueError("choose cargo or sccache for a paired report")
    expected = set(scaling.TARGETS) if control is None else {control, "session"}
    summary = list(scaling.summaries(path))
    with path.open(encoding="utf-8-sig") as stream:
        info, *rows = map(json.loads, stream)
    if set(info["modes"]) != expected:
        modes = "three matched modes" if control is None else f"only {control} and session"
        raise ValueError(f"expected {modes} in {path}")
    if "sccache" in expected and not info.get("sccache"):
        raise ValueError(f"missing sccache version in {path}")
    study, feedback, incremental = comparison_settings(info, path)
    if not info.get("cpu_profile") or "memory_bytes" not in info:
        raise ValueError(f"record {path} on Windows with --cpu-profile")
    config = {k: info[k] for k in ("project", "revision", "lock_sha256", "command", "rustc",
                                   "cargo", "platform", "logical_cpus", "memory_bytes",
                                   "profile", "rounds", "psutil")}
    config["sccache"] = info["sccache"] if "sccache" in expected else None
    config["tests"] = next(r["tests_sha256"] for r in rows if r["full"])
    config["study"] = study
    config["feedback"] = feedback
    config["input_io"] = "SKYFORGE_INPUT_IO" in info.get("session_options", {})
    for group in summary:
        selected = [r for r in rows if r["scenario"] == group["scenario"] and r["mode"] == group["mode"]]
        group["linkage"] = "incremental" if incremental else "compact"
        if incremental and group["mode"] == "session":
            if any(len(r.get("ilk_bytes", [])) != info["agents"] or min(r["ilk_bytes"]) <= 0
                   for r in selected):
                raise ValueError(f"missing MSVC linker database sizes in {path}")
        selected.sort(key=lambda r: r["trial"])
        group["waves"] = [scaling.wave_metrics(r) for r in selected]
        if group["scenario"] != "unchanged":
            group["processes"] = [process_windows(r, info["agents"]) for r in selected]
            group["resources"] = [resource_points(r) for r in selected]
            group["low_cpu"] = [low_cpu_intervals(points) for points in group["resources"]]
            if feedback and group["mode"] == "session":
                group["llvm"] = [llvm_decisions(r, info["agents"]) for r in selected]
            if study in ("retained", "rotation", "slots") and group["mode"] == "session":
                group["detail"] = [compiler_detail(r) for r in selected]
        group["passed"] = next(r["tests_passed"] for r in rows if r["full"])
        group["slowest_s"] = max(t for r in selected for t in r["durations_us"]) / 1e6
        if not {"compiler_cpu_s", "cpu_s", "peak_private_gib"}.issubset(group):
            raise ValueError(f"record {path} on Windows with --cpu-profile")
    return config, summary, info["binaries"]


def comparison(data):
    config = data[0][0]
    labels = {(item[1][0]["agents"], item[1][0]["linkage"]) for item in data}
    widths = {n for n, _ in labels}
    if (any(item[0] != config for item in data) or len(labels) != len(data)
            or len(widths) * len({kind for _, kind in labels}) != len(labels)):
        raise ValueError("different fixtures, machines, toolchains, tests or duplicate widths")
    return dict(runs=[row for _, groups, _ in data for row in groups],
                rebuilt=any(x[2] != data[0][2] for x in data),
                project=config["project"], study=config["study"], feedback=config["feedback"],
                rev=config["revision"][:9],
                cores=config["logical_cpus"], ram=round(config["memory_bytes"] / 2**30),
                compiler=config["rustc"].splitlines()[0], command=" ".join(config["command"]),
                cache=config["sccache"])


def render(paths, *, collection=False, control=None):
    # Different edit sequences have different Cargo baselines. Never
    # combine samples across studies, even in a multi-study report.
    studies = {}
    common = None
    for path in paths:
        item = compact(path, control=control)
        config = item[0]
        key = {k: v for k, v in config.items() if k not in ("study", "rounds", "feedback", "input_io")}
        if common is not None and common != key:
            raise ValueError("different fixtures, machines, toolchains or tests")
        common = key
        studies.setdefault(config["study"], []).append(item)
    if not studies or (len(studies) != 1 and not collection):
        raise ValueError("expected a single study unless --collection is selected")
    result = [comparison(sorted(studies[study], key=lambda pair: pair[1][0]["agents"]))
              for study in ("local", "checkpoint", "retained", "rotation", "module", "pool", "delta", "slots", "mixed", "feedback",
                            "function64", "feedback64")
              if study in studies]
    return PAGE.replace("__DATA__", json.dumps(result, separators=(",", ":")).replace("<", "\\u003c"))


PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Skyforge | Concurrent warm builds</title>
<style>
*{box-sizing:border-box}body{margin:0;background:#f5f6f7;color:#162d3d;font-family:system-ui,sans-serif;font-size:15px}
main{max-width:1050px;margin:auto;padding:38px 24px}header{display:flex;align-items:center;justify-content:space-between;
gap:12px;flex-wrap:wrap}header b,h2,th{font-size:12px;letter-spacing:1.3px;text-transform:uppercase}
h1{margin:19px 0 4px;font-size:clamp(26px,4vw,42px);letter-spacing:-1.5px;font-weight:660}h2{margin:0}
p{line-height:1.55;color:#465e6e;margin:8px 0}code{font-size:13px;overflow-wrap:anywhere}header b{color:#007364}
small,footer{color:#4b6473;font-size:13px}nav{display:flex;gap:14px;align-items:center;justify-content:space-between;flex-wrap:wrap;
margin:26px 0 12px}button,select{font:inherit;font-size:14px;color:inherit;border:1px solid #bdc9d1;background:white;
padding:9px 14px;border-radius:7px;cursor:pointer}button[aria-pressed=true]{background:#1d3949;color:white;border-color:#1d3949}
button:focus-visible,select:focus-visible{outline:3px solid #cf7917}#cases{display:flex;gap:6px;flex-wrap:wrap}
section{background:white;border:1px solid #d9e1e6;border-radius:13px;margin-bottom:16px;padding:22px 26px}
.heading{display:flex;align-items:baseline;gap:13px;justify-content:space-between;flex-wrap:wrap}
.choices{display:flex;align-items:baseline;gap:12px;flex-wrap:wrap;margin-top:15px}
.choices label{max-width:100%}select{max-width:100%}#total td,#total th{text-align:right}
#overview{margin:15px 0;border:1px solid #ccd9dd;border-radius:10px;background:white;padding:14px 18px}
#overview summary{font-weight:620;cursor:pointer;color:#145f5b}
#overview th:first-child,#overview td:first-child{text-align:left}
#overview button{border:0;padding:3px 0;text-align:left;font-weight:590;color:#126765;text-decoration:underline;
text-decoration-color:#a2c6c3;text-underline-offset:3px}
#overview small{display:block;line-height:1.5;margin-top:12px}
#overview tbody tr:hover,#overview tr:focus-within{background:#f3f8fa}
.group{margin-top:18px;padding-top:12px;border-top:1px solid #e1e8ed}.group strong{display:block;margin-bottom:8px}
.row{display:grid;grid-template-columns:140px minmax(60px,1fr) 98px 88px;align-items:center;gap:8px;margin:9px 0}
.bar{position:relative;background:#edf2f5;height:15px;border-radius:3px}.fill{background:var(--color);height:100%;border-radius:3px}
.dot{position:absolute;width:8px;height:8px;padding:0;border-radius:50%;top:3.5px;border:1.5px solid white;
background:#092738;transform:translateX(-50%);box-shadow:0 0 0 1px #0927383f}.name{color:var(--color);font-weight:630}
button.dot:is(:hover,:focus-visible){transform:translateX(-50%) scale(1.6);z-index:1}
.number,td{font-variant-numeric:tabular-nums;text-align:right}.up{color:#00695c}.down{color:#9b4229}
.scroll{overflow-x:auto}table{border-collapse:collapse;width:100%;font-size:14px;white-space:nowrap;margin-top:14px}
th,td{border-bottom:1px solid #e1e8ed;text-align:right;padding:8px 10px}th{font-size:10px;color:#4b6473}
td:nth-child(2),th:nth-child(2){text-align:left}tbody+tbody tr:first-child{border-top:2px solid #bccbd5}
footer{line-height:1.6}#note{margin:15px 0 0;font-size:13px}label{font-size:13px}
.clock{margin:14px 0 0;padding-top:12px;border-top:1px solid #e1e8ed}
.lane{display:grid;grid-template-columns:55px 1fr;align-items:center;gap:8px;margin:4px 0}
.clock small,.clock b,.lane{font-size:13px;font-variant-numeric:tabular-nums}
.tracks{position:relative;background:#f3f6f7 repeating-linear-gradient(90deg,#d2dfe5 0 1px,transparent 1px 25%)}
.tracks span{position:absolute;height:3px;min-width:1px;border-radius:1px}
.ticks{display:flex;justify-content:space-between;margin:6px 0 0 63px;color:#455a68;font-size:12px}
:is(#usage,#footprint) :is(td,th){text-align:right}:is(#usage,#footprint) :is(td,th):first-child{text-align:left}
#profile{display:grid;grid-template-columns:49px auto;margin-top:18px;font-size:12px;color:#455a68}
#plot{width:100%;height:180px;display:block;overflow:visible;grid-column:2}
#yLabels{display:flex;flex-direction:column-reverse;justify-content:space-between;height:198px;margin:-9px 0}
#xLabels{grid-column:2;margin:9px 0}#keys{display:flex;flex-wrap:wrap;gap:8px 20px;font-size:13px;margin:12px 0 6px}
#keys span{font-weight:620}#sampleTime{font-variant-numeric:tabular-nums}
#cursor{width:100%;margin:6px 0;grid-column:2;accent-color:#38516c}
#pauses button{font-size:13px;margin:5px 6px 0 0}#pauses p,#pauseNote{font-size:13px}
.budget{margin-top:20px;border-top:1px solid #d9e1e6;padding-top:18px}
.budgetLine{display:grid;grid-template-columns:145px 1fr 90px;gap:8px;align-items:center;margin:9px 0}
.budgetLine b{font-size:13px;color:var(--color)}.budgetLine .number{font-size:13px}
@media(max-width:650px){main{padding:20px 12px}section{padding:15px}.row{grid-template-columns:95px 1fr 67px 58px;
font-size:12px;gap:4px}button,select{padding:8px 7px;font-size:12px}#cases{gap:4px}
.budgetLine{grid-template-columns:111px 1fr 65px;gap:5px}.budgetLine b{font-size:12px}}
</style></head><body><main>
<header><b>Skyforge / Build measurements</b><small id="host"></small></header>
<h1>Concurrent warm builds</h1>
<details id="overview" hidden>
<summary>Compare wall time, CPU and memory across workloads</summary>
<div class="choices">
<label>Worktrees <select id="compareWidth"></select></label>
<label>Compare Skyforge with <select id="compareBase"></select></label>
<label><input type="checkbox" id="withEntry"> Include opening build</label></div>
<small id="compareHelp"></small>
<div class="scroll"><table aria-describedby="compareHelp"><thead><tr>
<th>Workload</th><th>Skyforge link</th><th>Waves</th><th>Wall</th><th>Job CPU</th>
<th>rustc CPU</th><th>Peak private</th></tr></thead><tbody id="compareRows"></tbody></table></div>
<small>Choose a workload for the individual measurements. Each row has its own control.
MSVC incremental links are for development. The 64-unit studies change code generation in every mode.</small>
</details>
<div class="choices">
<label id="studyLabel">Edit pattern <select id="study"></select></label>
<label id="linkageLabel">Comparison <select id="linkage"></select></label></div>
<p id="description"></p><code id="command"></code>
<p id="warning" hidden>Development only. Skyforge uses incremental MSVC linking without dead-code removal or identical-code folding. This produces larger executables. Each comparison has its own control measurements.</p>
<nav><div id="cases" role="group" aria-label="Build scenario"></div>
<label>Measure <select id="metric"></select></label></nav>
<section aria-live="polite"><div class="heading"><h2 id="title"></h2><small id="legend"></small></div>
<div id="chart"></div><p id="note"></p><div id="pauses" hidden></div></section>
<section id="cumulative">
<div class="heading"><h2>Including the opening build</h2>
<label>Subsequent edits <select id="repeats"></select></label></div>
<p id="sumLabel"></p>
<div class="scroll"><table id="total"><thead><tr id="totalColumns"><th>Worktrees</th></tr></thead><tbody></tbody></table></div>
<p><small>Totals start with the first command on prepared targets. They exclude unchanged builds and time spent running tests.</small></p>
</section>
<section id="processes" hidden>
<div class="heading"><h2 id="inside">Inside an edited wave</h2>
<div><label>Worktrees <select id="width"></select></label> <label id="waveLabel">Wave <select id="wave"></select></label></div></div>
<p>Each line shows one process from creation to exit. A compiler can wait for its linker. The lines include waiting time and overlap. Compiler probes are excluded from the tracks and included in the job totals.</p>
<div id="tracks"></div>
<small>All modes use the same scale in seconds. Process offsets start just before dispatch. Each mode ran separately.</small>
<div class="scroll"><table id="usage"><thead><tr><th>Mode</th><th>Wall, s</th><th>Job CPU, s</th>
<th>Avg. CPUs</th><th>rustc CPU, s</th><th>Cargo CPU, s</th><th>Link CPU, s</th></tr></thead><tbody></tbody></table></div>
<small>Average CPUs equals job CPU seconds divided by elapsed seconds. Tool totals can omit short-lived processes.</small>
<div class="scroll"><table id="footprint"><thead><tr><th>Mode</th><th>Private WS</th><th>Total WS</th><th>Commit</th>
<th>Job peak</th><th>Gap, ms</th><th>Read, MiB</th><th>Write, MiB</th></tr></thead><tbody></tbody></table></div>
<small>Memory in GiB. Private working set counts resident private pages. Total working set can count shared pages repeatedly.
Commit counts private bytes. These are sampled wave peaks. Gap is the longest sampling interval.
Job peak is the Windows commit high-water mark through the last timed sample, including opening and validation.
Reads and writes include cached and non-disk I/O.</small>
<p id="gapNote" hidden></p>
<div id="drivePanel" hidden>
<div class="scroll"><table id="drive"><thead><tr><th>Mode</th><th>Queue</th><th>Avg. queue</th>
<th>Read, ms</th><th>Write, ms</th><th>Modified, MiB</th><th>Probe, ms</th></tr></thead><tbody></tbody></table></div>
<small>Peak readings across the wave. Queue counts requests outstanding on the logical drive.
Average queue depth and read and write latency are the largest interval averages. The drive includes all
processes and delayed writes. Modified pages cover the whole machine. Probe shows the longest counter read.
These figures can help explain a stall, but cannot attribute one to a particular build.</small>
</div>
<p id="llvm" hidden></p>
<p id="objectWork" hidden></p>
<div class="budget" id="samples" hidden>
<div class="heading"><h2>Resources during the wave</h2>
<label>Plot <select id="signal"><option value="1">Average CPUs per interval</option>
<option value="2">Private memory in GiB</option><option value="3">Working set in GiB</option></select></label></div>
<div id="profile"><div id="yLabels"></div>
<svg id="plot" role="img" aria-label="Resource use by elapsed time" viewBox="0 0 800 180" preserveAspectRatio="none"></svg>
<div class="ticks" id="xLabels"></div><input id="cursor" type="range" min="0" max="1000" value="250" aria-label="Inspect elapsed time"></div>
<div id="keys" aria-live="polite"></div>
<small id="sampleNote"></small><p id="pauseNote" hidden></p>
</div>
<div class="budget" id="budget" aria-live="polite">
<div class="heading"><h2>CPU budget for this wave</h2>
<label>Target speedup over <span id="goalBase"></span> <select id="goal"><option value="2">2×</option><option value="5">5×</option><option value="10" selected>10×</option></select></label></div>
<p id="deadline"></p><div id="costs"></div><p id="constraint"></p>
<small>The budget assumes every logical CPU can work for the entire target time. Dependencies and serial work can make that impossible. Compiler CPU is included in job CPU.</small>
</div>
</section>
<section><h2>Across all waves</h2><p>Latency percentiles cover individual commands. Wall totals count each concurrent wave once. CPU totals include all worktrees. All times are in seconds.</p>
<div class="scroll"><table id="latency"><thead><tr><th>Worktrees</th><th>Mode</th><th>Commands</th>
<th>p50</th><th>p95</th><th>p99</th><th>Max</th><th>Wall total</th><th>CPU total</th></tr></thead></table></div>
<p><small>Nearest-rank percentiles pool the individual commands. With fewer than 100 commands, p99 can be the slowest sample.</small></p></section>
<footer id="details"></footer>
</main><script>
const studies=__DATA__;
const $=id=>document.getElementById(id);
const formats={
 wall_s:["End-to-end wall time","s","A wave ends when the last linked test executable is ready."],
 cpu_s:["Aggregate CPU time","s","Measured Windows Job CPU includes Cargo, compilers, linkers, helpers and the metering worker."],
 user_cpu_s:["User CPU time","s","Process CPU spent executing user-mode code across the whole Job."],
 kernel_cpu_s:["Kernel CPU time","s","Process CPU spent executing kernel-mode code across the whole Job."],
 compiler_cpu_s:["Compiler CPU time","s","CPU used by observed rustc processes, including the Skyforge driver. Very short processes can escape sampling."],
 linker_cpu_s:["Linker CPU time","s","Linker CPU excludes time waiting for a link slot."],
 cargo_cpu_s:["Cargo CPU time","s","CPU of observed Cargo processes, including prepared sessions."],
 peak_private_gib:["Peak private memory","GiB","Each wave uses the highest sampled sum of private memory across live child processes."],
 peak_working_set_gib:["Peak working set","GiB","Summed working sets can count shared mappings more than once. Samples can miss brief peaks."],
 peak_private_ws_gib:["Peak private working set","GiB","Highest sampled sum of resident pages private to each process. This excludes shared mappings."],
 private_gib_seconds:["Private memory over time","GiB·s","Area under the sampled private memory curve over the measurement window."],
 working_set_gib_seconds:["Working set over time","GiB·s","Area under the sampled working set curve. Shared mappings may count more than once."],
 private_ws_gib_seconds:["Private working set over time","GiB·s","Area under the sampled private working set curve. One GiB held for one second contributes one GiB·s."],
 retained_private_mib:["Retained private memory","MiB","Child process memory just after completion, before idle shutdown. The benchmark keeps sessions open."],
 retained_private_ws_mib:["Retained private working set","MiB","Private resident memory sampled after the wave and before idle shutdown."],
 read_mib:["Logical reads","MiB","Transfer counts include cached and non-disk I/O."],
 write_mib:["Logical writes","MiB","Transfer counts include cached and non-disk I/O."]
};
const modes={cargo:["Cargo","#38516c"],sccache:["sccache","#9f591f"],session:["Skyforge session","#007366"]};
// The renderer requires the same mode set across all input files. Give
// the columns a consistent order even if a run started with Skyforge.
const order=Object.keys(modes).filter(mode=>studies[0].runs.some(r=>r.mode===mode));
const baseline=order[0],baseName=modes[baseline][0];
for(const id of order.filter(id=>id!=="session"))$("compareBase").add(new Option(modes[id][0],id));
$("compareBase").disabled=$("compareBase").length===1;
$("goalBase").textContent=baseName;
for(const name of [...order.map(id=>id==="session"?"Skyforge":modes[id][0]),baseName+" / Skyforge"]){
 const column=document.createElement("th");column.textContent=name;$("totalColumns").append(column);
}
const cases={edit:"Edited",unchanged:"Unchanged",open:"First edit on entry"};
let scenario="edit";
let data,widths;
const studyNames={local:"Local edit",module:"Add or remove a module",pool:"Module edit · shared layout",mixed:"One module change per wave",
 checkpoint:"Local edit · periodic checkpoints",
 retained:"Local edit · retained objects",rotation:"Local edit · rotate checkpoint inputs",slots:"Module edit · stable linker names",
 delta:"Module edit · incremental LINK",
 feedback:"Local edit · compiler feedback",function64:"Isolate a function · 64 units",feedback64:"Compiler feedback · 64 units"};
for(const item of studies)$("study").add(new Option(studyNames[item.study],item.study));
if(studies.some(item=>item.study==="rotation"))$("study").value="rotation";
else if(studies.some(item=>item.study==="retained"))$("study").value="retained";
$("studyLabel").hidden=studies.length===1;
function compareWorkloads(){
 const width=Number($("compareWidth").value),control=$("compareBase").value,entry=$("withEntry").checked;
 const name=modes[control][0];
 $("compareHelp").textContent=name+" divided by Skyforge. Values above 1× favor Skyforge. Times sum all edit waves"+
  (entry?" and the opening build":"")+". Memory uses the highest sampled private bytes in those waves. Unchanged builds are excluded.";
 const body=$("compareRows");body.replaceChildren();
 for(const item of studies){
  const rows=item.runs.filter(r=>r.agents===width&&(r.scenario==="edit"||(entry&&r.scenario==="open")));
  for(const linkage of new Set(rows.map(r=>r.linkage))){
   const waves=mode=>rows.filter(r=>r.linkage===linkage&&r.mode===mode).flatMap(r=>r.waves);
   const base=waves(control),session=waves("session");
   const tr=body.insertRow(),action=document.createElement("button");
   action.textContent=studyNames[item.study];
   action.setAttribute("aria-label",action.textContent+" · "+linkage+" · "+width+" worktrees");
   action.onclick=()=>{
    $("study").value=item.study;chooseStudy();$("linkage").value=linkage;
    $("width").value=width;$("metric").value="wall_s";
    const tab=document.querySelector('[data-case="edit"]');
    tab.click();$("overview").open=false;tab.focus({preventScroll:true});
    $("overview").scrollIntoView({block:"start"});
   };
   tr.insertCell().append(action);
   tr.insertCell().textContent=linkage==="incremental"?"MSVC incremental":"Compact";
   tr.insertCell().textContent=session.length;
   for(const field of ["wall_s","cpu_s","compiler_cpu_s","peak_private_gib"]){
    const cost=items=>items.reduce((n,w)=>field==="peak_private_gib"?Math.max(n,w[field]):n+w[field],0);
    const a=cost(base),b=cost(session),cell=tr.insertCell(),unit=field==="peak_private_gib"?" GiB":" s";
    cell.textContent=a>0&&b>0?(a/b).toFixed(2)+"×":"—";
    cell.title=name+" "+a.toFixed(2)+unit+" / Skyforge "+b.toFixed(2)+unit;
    cell.className=a>0&&b>0?(a>b?"up":a<b?"down":""):"";
   }
  }
 }
}
if(studies.length>1){
 const sizes=[...new Set(studies.flatMap(s=>s.runs.map(r=>r.agents)))].sort((a,b)=>b-a);
 for(const width of sizes)$("compareWidth").add(new Option(width,width));
 for(const name of ["compareBase","compareWidth","withEntry"])$(name).onchange=compareWorkloads;
 $("overview").hidden=false;compareWorkloads();
}
function chooseStudy(){
 data=studies.find(item=>item.study===$("study").value);
 const chosen=$("metric").value;
 for(const id of ["width","wave","linkage","metric","repeats"])$(id).replaceChildren();
 widths=[...new Set(data.runs.map(r=>r.agents))];
for(const n of widths) $("width").add(new Option(n,n));
$("width").value=widths.at(-1);
const rounds=data.runs.find(r=>r.scenario==="edit").trials;
for(let i=1;i<=rounds;++i) $("wave").add(new Option(i,i));
for(let i=0;i<=rounds;++i) $("repeats").add(new Option(i,i));
$("repeats").value=rounds;
for(const [id,label] of [["compact","Compact link · default"],["incremental","Incremental LINK · experimental"]]){
 if(data.runs.some(r=>r.linkage===id)) $("linkage").add(new Option(label,id));
}
$("linkageLabel").hidden=$("linkage").length===1;
$("host").textContent="Windows  ·  "+data.cores+" logical CPUs  ·  "+data.ram+" GiB RAM";
$("description").textContent=data.project+" @ "+data.rev+"  /  Independent Git worktrees, synchronized starts, incremental release compilation.";
if(["local","checkpoint","retained","rotation"].includes(data.study))$("description").textContent+=" Each worktree changes the same function differently.";
if(data.study==="checkpoint"){
 $("description").textContent+=" The experimental compiler batches native object copies and can defer up to two saves of the incremental cache. Every edit still compiles and links.";
}
if(["module","pool","delta","slots"].includes(data.study)) {
 $("description").textContent+=" Each edit adds or removes a helper submodule. Skyforge runs an experimental compiler that tries to place new code with its caller. All modes use the default codegen unit count.";
}
if(data.study==="mixed") {
 $("description").textContent+=" One worktree adds or removes a helper submodule. The others change conditions inside existing functions. Skyforge runs the same experimental caller placement as the full module study.";
}
if(data.study==="function64") {
 $("description").textContent+=" All modes use 64 codegen units. Skyforge runs an experimental compiler that can isolate one edited function. Compare speeds within this profile.";
}
if(data.study==="feedback64")$("description").textContent+=" All modes use 64 codegen units.";
if(data.feedback)$("description").textContent+=" The experimental compiler can separate a repeatedly edited module after an expensive LLVM rebuild.";
if(["pool","delta","slots"].includes(data.study)) {
 $("description").textContent+=" A worktree with no local layout can check a shared placement hint against its own compiler history.";
}
if(data.study==="delta")$("description").textContent+=" The driver keeps a private layout to stabilize changed object filenames for LINK.";
if(["retained","rotation","slots"].includes(data.study)){
 $("description").textContent+=" Skyforge can defer up to five consecutive checkpoint saves and read previous ThinLTO bitcode directly on those builds.";
 $("description").textContent+=data.study==="slots"?" A private session directory keeps linker filenames stable when objects change.":
  " The compiler keeps verified native objects at names based on their contents.";
 if(data.study==="rotation")$("description").textContent+=" Full saves can reuse existing file names from a retired checkpoint. The compiler also reads metadata and incremental state through guarded read-only mappings.";
}
$("command").textContent=data.command;
$("details").textContent=[data.compiler,data.cache].filter(Boolean).join("  ·  ")+". Each target was primed before measurement. The harness checked every edit and ran all "+data.runs[0].passed+" selected tests per final binary outside timing. The first edit on entry includes Skyforge session setup. Later commands reuse the prepared session.";
if (data.rebuilt) $("details").textContent+=" The report includes different Skyforge builds. Compare modes within a width and comparison.";
for (const [id,[name]] of Object.entries(formats))
 if(data.runs.every(r=>Number.isFinite(r[id]))) $("metric").add(new Option(name,id));
 if(chosen&&[...$("metric").options].some(option=>option.value===chosen))$("metric").value=chosen;
 draw();
}
for (const [id,title] of Object.entries(cases)){
 const button=document.createElement("button"); button.textContent=title;button.dataset.case=id;
 button.onclick=()=>{scenario=id;draw()};$("cases").append(button)
}
function drawBudget(runs,i){
 const base=runs.find(r=>r.mode===baseline).waves[i],sf=runs.find(r=>r.mode==="session").waves[i];
 const goal=Number($("goal").value),seconds=base.wall_s/goal,ceiling=seconds*data.cores;
 const compiler=sf.compiler_cpu_s,job=sf.cpu_s;
 $("budget").hidden=!(ceiling>0&&compiler>0&&job>0);
 if($("budget").hidden)return;
 const time=v=>v.toFixed(2)+" s";
 $("deadline").textContent="At "+goal+"×, the "+time(base.wall_s)+" "+baseName+" wave would have to finish in "+time(seconds)+
  ". Across "+data.cores+" logical CPUs that allows up to "+ceiling.toFixed(2)+" CPU seconds.";
 const detail=runs.find(r=>r.mode==="session").detail?.[i];
 const bars=[["CPU budget",ceiling,"#9f591f"]];
 if(detail)bars.push(["Front end",detail.frontend_s,"#2c7e9f"]);
 bars.push(["Skyforge rustc",compiler,"#007366"],["Skyforge job",job,"#38516c"]);
 const limit=Math.max(...bars.map(b=>b[1]));
 $("costs").replaceChildren();
 for(const [name,value,color] of bars){
  const line=document.createElement("div");line.className="budgetLine";line.style.setProperty("--color",color);
  line.innerHTML='<b></b><div class="bar"><div class="fill"></div></div><span class="number"></span>';
  line.firstChild.textContent=name;line.querySelector(".fill").style.width=(100*value/limit)+"%";
  line.lastChild.textContent=time(value);$("costs").append(line);
 }
 const factor=v=>(v/ceiling).toFixed(2)+"× the CPU budget.";
 $("constraint").textContent=detail&&detail.frontend_s>ceiling?"Expansion and analysis alone used "+factor(detail.frontend_s):
  compiler>ceiling?"The compiler alone used "+factor(compiler):
  job>ceiling?"The full Skyforge build used "+factor(job):
  "The measured CPU work fits the budget. Its order and available parallelism still determine elapsed time.";
}
function drawUsage(runs,i){
 const body=$("usage").tBodies[0],memory=$("footprint").tBodies[0];
 const drive=$("drive").tBodies[0];
 $("drivePanel").hidden=!runs.some(r=>Number.isFinite(r.waves[i].drive_max_queue));
 body.replaceChildren();memory.replaceChildren();drive.replaceChildren();
 for(const r of runs){
  const w=r.waves[i];
  const add=(table,values)=>{
   const row=table.insertRow();
   row.insertCell().textContent=modes[r.mode][0];row.cells[0].style.color=modes[r.mode][1];
   for(const v of values)row.insertCell().textContent=Number.isFinite(v)?v.toFixed(2):"—";
  };
  add(body,[w.wall_s,w.cpu_s,w.cpu_s/w.wall_s,w.compiler_cpu_s,w.cargo_cpu_s,w.linker_cpu_s]);
  add(memory,[w.peak_private_ws_gib,w.peak_working_set_gib,w.peak_private_gib,r.arm_peak_commit_gib,
              w.sample_gap_ms,w.read_mib,w.write_mib]);
  if(!$("drivePanel").hidden) add(drive,[w.drive_max_queue,w.drive_max_avg_queue,w.drive_max_avg_read_ms,
      w.drive_max_avg_write_ms,w.host_max_modified_mib,w.disk_max_sample_ms]);
 }
 const gaps=runs.filter(r=>r.waves[i].sample_gap_ms>500).map(
  r=>modes[r.mode][0]+" ("+(r.waves[i].sample_gap_ms/1000).toFixed(2)+" s)");
 $("gapNote").hidden=!gaps.length;
 $("gapNote").textContent="Sampling gaps exceeded half a second for "+gaps.join(", ")+
  ". Wave peaks may miss short memory spikes. Job CPU includes these intervals.";
 const session=runs.find(r=>r.mode==="session"),decisions=session.llvm?.[i];
 const work=session.detail?.[i];
 $("objectWork").hidden=!work;
 if(work){
  let text="Skyforge deferred "+work.deferred+" of "+session.agents+" checkpoint saves and read "+
   work.bitcode.toLocaleString()+" bitcode inputs directly.";
  if(Number.isFinite(work.existing))text+=" It used "+work.existing.toLocaleString()+" existing object names.";
  if(Number.isFinite(work.object_ms))text+=" Object preparation spanned a median "+work.object_ms.toFixed(1)+
   " ms per compiler and could overlap other work.";
  if(work.recycled_objects||work.recycled_bitcode)text+=" The compiler kept "+
   work.recycled_bitcode.toLocaleString()+" bitcode names and "+work.recycled_objects.toLocaleString()+
   " object names in place for the checkpoint and moved "+work.recycle_moved.toLocaleString()+" fresh files.";
  if(Number.isFinite(work.copies))text+=" The adapter hashed "+(work.hash_bytes/1048576).toFixed(2)+
   " MiB of native objects, made "+work.copies.toLocaleString()+" private copies ("+
   (work.copy_bytes/1048576).toFixed(2)+" MiB) and created "+work.links.toLocaleString()+" hardlinks.";
  $("objectWork").textContent=text+" Frontend CPU covers expansion and analysis within rustc.";
 }
 $("llvm").hidden=!decisions;
 if(decisions){
  const d=decisions;
  const count=(n,what)=>n+" "+what+(n===1?"":"s");
  let msg="Across Skyforge compilers, LLVM selected "+count(d.lto_copy,"native object")+" for reuse and chose to optimize "+
   count(d.lto_optimize,"unit")+".";
  if(d.colocated_inputs)msg+=" Skyforge grouped "+count(d.colocated_inputs,"new module")+" with the calling code.";
  if(d.focused_module)msg+=" Skyforge separated "+count(d.focused_module,"repeatedly edited module")+".";
  $("llvm").textContent=msg+" CPU time is measured separately.";
 }
 $("samples").hidden=!runs.every(r=>r.resources[i]);
 if($("samples").hidden)return;
 const key=Number($("signal").value),cpu=key===1,plot=$("plot");
 const series=runs.map(r=>{
  const samples=r.resources[i];
  const points=cpu?samples.slice(1).map(([t,c],j)=>{
   const [start,prev]=samples[j];return [start,t,(c-prev)/(t-start)]
  }):samples.map(p=>[p[0],p[0],p[key]/2**30]);
  return {label:modes[r.mode][0],color:modes[r.mode][1],points};
 });
 const maxTime=Math.ceil(Math.max(...series.map(s=>s.points.at(-1)[1]))/1e6)*1e6;
 const maxValue=Math.max(1,Math.ceil(Math.max(...series.map(s=>Math.max(...s.points.map(p=>p[2]))))));
 const x=us=>800*us/maxTime,y=v=>180*(1-v/maxValue);
 const path=(d,color,width,dash="")=>{
  const line=document.createElementNS("http://www.w3.org/2000/svg","path");
  for(const [k,v] of Object.entries({d,stroke:color,fill:"none","stroke-width":width,
    "vector-effect":"non-scaling-stroke","stroke-dasharray":dash||"none"}))line.setAttribute(k,v);
  plot.append(line);return line;
 };
 plot.replaceChildren();$("xLabels").replaceChildren();$("yLabels").replaceChildren();
 const intervals=[];
 for(const r of runs){
  const [name,color]=modes[r.mode];
  for(const [start,end,used] of r.low_cpu[i]){
   const band=document.createElementNS("http://www.w3.org/2000/svg","rect");
   for(const [k,v] of Object.entries({x:x(start),width:x(end)-x(start),height:180,fill:color,opacity:0.11}))
    band.setAttribute(k,v);
   plot.append(band);
   const alive=r.processes[i]?.[1].filter(([a,b])=>a<=start/1e6&&b>=end/1e6).length;
   intervals.push(name+" used "+(used/1e6).toFixed(2)+" CPU seconds between "+(start/1e6).toFixed(2)+
    " and "+(end/1e6).toFixed(2)+" seconds."+(alive?" "+alive+" linker process"+(alive===1?" was":"es were")+
    " present throughout that interval.":""));
  }
 }
 $("pauseNote").hidden=!intervals.length;
 $("pauseNote").textContent=intervals.join(" ");
 for(let j=0;j<=4;j++){
  const tag=(id,text)=>{const el=document.createElement("span");el.textContent=text;$(id).append(el)};
  tag("xLabels",maxTime/4e6*j+" s");tag("yLabels",maxValue/4*j);
  path("M0 "+y(maxValue/4*j)+"h800 M"+200*j+" 0v180","#dce4ea",1);
 }
 for(const s of series){
  const d=s.points.map(([a,b,v],j)=>(j&&(cpu||a-s.points[j-1][1]<=500000)?"L":"M")+
    x(a)+" "+y(v)+(cpu?"H"+x(b):"")).join(" ");
  path(d,s.color,1.9);
 }
 const line=path("","#324454",1,"4 3");
 const inspect=()=>{
  const t=Number($("cursor").value)*maxTime/1000;
  line.setAttribute("d","M"+x(t)+" 0v180");
  const when=(t/1e6).toFixed(2)+" s";
  $("cursor").setAttribute("aria-valuetext",when);
  $("keys").replaceChildren(when);
  for(const s of series){
   const p=s.points;
   const match=t<p[0][0]||t>p.at(-1)[1]?null:cpu?p.find(v=>t<=v[1]):
    p.reduce((a,b)=>Math.abs(a[0]-t)<=Math.abs(b[0]-t)?a:b);
   const label=document.createElement("span");label.style.color=s.color;
   const observed=match&&(cpu||Math.abs(t-match[0])<=250000);
   label.textContent=s.label+"  "+(observed?match[2].toFixed(2)+(cpu?" CPUs":" GiB"):"—");
   $("keys").append(label);
  }
 };
 $("cursor").oninput=inspect;inspect();
 $("sampleNote").textContent="Move the slider to compare the same elapsed time. A dash means no observation. "+
  (cpu?"Each step averages the job CPU change over the actual interval. The sampler targets 250 ms. Windows rounds CPU counters.":
  "Lines break across gaps over 500 ms. The slider shows the nearest reading within 250 ms. Peaks above use the finer memory samples.");
}
function drawProcesses(){
 const opening=scenario==="open";
 const n=Number($("width").value),i=opening?0:Number($("wave").value)-1;
 const runs=data.runs.filter(r=>r.linkage===$("linkage").value&&r.scenario===scenario&&r.agents===n);
 $("processes").hidden=scenario==="unchanged"||!inspectable(runs);
 if($("processes").hidden)return;
 $("inside").textContent=opening?"Inside the first edit on entry":"Inside an edited wave";
 $("waveLabel").hidden=opening;
 drawBudget(runs,i);drawUsage(runs,i);
 const body=$("tracks");body.replaceChildren();
 if(!runs.every(r=>r.processes[i])){
  body.textContent="Incomplete process observations for this wave.";return
 }
 const limit=Math.ceil(Math.max(...runs.flatMap(r=>[r.waves[i].wall_s,...r.processes[i].flat().map(p=>p[1])])));
 const t=x=>x.toFixed(2)+" s";
 for(const r of runs){
  const [name,color]=modes[r.mode],times=r.processes[i],box=document.createElement("div");
  box.className="clock";box.innerHTML='<div class="heading"><b></b><small></small></div>';
  const label=box.querySelector("b");label.textContent=name;label.style.color=color;
  box.querySelector("small").textContent="First rustc "+t(times[0][0][0])+"  ·  First link "+t(times[1][0][0])+"  ·  Wall "+t(r.waves[i].wall_s);
  for(const [j,windows] of times.entries()){
   const lane=document.createElement("div");lane.className="lane";lane.textContent=j?"Linker":"rustc";
   const track=document.createElement("div");track.className="tracks";track.style.height=(n*4)+"px";
   windows.forEach(([start,end],h)=>{
    const bar=document.createElement("span");bar.style.background=j?"#786098":color;
    bar.style.left=(100*start/limit)+"%";bar.style.width=(100*(end-start)/limit)+"%";
    bar.style.top=(h*4)+"px";bar.title=t(start)+" to "+t(end)+" ("+t(end-start)+")";track.append(bar);
   });
   lane.append(track);box.append(lane)
  }
  body.append(box)
 }
 const ticks=document.createElement("div");ticks.className="ticks";
 for(let j=0;j<=4;++j){const x=document.createElement("span");x.textContent=(limit*j/4)+" s";ticks.append(x)}
 body.append(ticks);
}
for(const id of ["width","wave","goal","signal"])$(id).onchange=drawProcesses;
function inspectWave(n,i){
 $("width").value=n;
 if(scenario==="edit")$("wave").value=i+1;
 drawProcesses();
 $(scenario==="open"?"width":"wave").focus({preventScroll:true});$("processes").scrollIntoView({block:"start"});
}
function inspectable(rows){
 return rows.some(r=>r.processes?.some(Boolean))||rows.every(r=>r.resources?.some(Boolean));
}
function waveName(i){return scenario==="open"?"First edit on entry":"Wave "+(i+1)}
function showPauses(rows){
 const box=$("pauses");box.replaceChildren();box.hidden=true;
 for(const r of rows){
  const matched=rows.filter(other=>other.agents===r.agents);
  if(!inspectable(matched))continue;
  r.low_cpu.forEach((intervals,i)=>{
   if(!intervals.length||!matched.every(other=>other.resources[i]))return;
   if(box.hidden){
    const p=document.createElement("p");
    p.textContent="The shaded intervals used less than half of one CPU across the entire job for at least two seconds. These intervals count toward elapsed time. Select one to inspect the measurements.";
    box.append(p);box.hidden=false;
   }
   const maxTime=Math.ceil(Math.max(...matched.map(other=>other.resources[i].at(-1)[0]))/1e6)*1e6;
   for(const [start,end] of intervals){
    const b=document.createElement("button");b.style.color=modes[r.mode][1];
    b.textContent=modes[r.mode][0]+" · "+r.agents+" worktrees · "+waveName(i)+" · "+((end-start)/1e6).toFixed(2)+" s";
    b.setAttribute("aria-controls","samples");
    b.onclick=()=>{
     $("cursor").value=Math.round((start+end)*500/maxTime);
     $("signal").value="1";inspectWave(r.agents,i);
     $("cursor").focus({preventScroll:true});$("samples").scrollIntoView({block:"start"});
    };
    box.append(b);
   }
  });
 }
}
function totals(){
 const k=$("metric").value, [title,unit]=formats[k];
 $("cumulative").hidden=scenario!=="edit"||!(k.endsWith("_s")||k.endsWith("_gib_seconds")||k==="read_mib"||k==="write_mib");
 if($("cumulative").hidden)return;
 const n=Number($("repeats").value),body=$("total").tBodies[0];
 $("sumLabel").textContent=title+" in "+(unit==="s"?"seconds":unit)+" across "+(n+1)+" concurrent build wave"+(n?"s":"")+".";
 body.replaceChildren();
 for (const width of widths){
  const r=data.runs.filter(x=>x.linkage===$("linkage").value&&x.agents===width);
  const values=order.map(mode=>{
   const find=s=>r.find(x=>x.scenario===s&&x.mode===mode);
   return find("edit").waves.slice(0,n).reduce((a,w)=>a+w[k],find("open").waves[0][k]);
  });
  const tr=body.insertRow();
  for(const v of [width,...values.map(v=>v.toFixed(2)),values.at(-1)>0?(values[0]/values.at(-1)).toFixed(2)+"×":"—"])
   tr.insertCell().textContent=v;
 }
}
function draw(){
 const kind=$("linkage").value;
 $("warning").hidden=kind!=="incremental";
 const k=$("metric").value,[title,unit,note]=formats[k],rows=data.runs.filter(r=>r.scenario===scenario&&r.linkage===kind);
 const top=Math.max(0.001,...rows.map(r=>Math.max(...r.waves.map(w=>w[k]))));
 const ratio=x=>Math.min(100,100*x/top);
 for(const b of $("cases").children)b.setAttribute("aria-pressed",b.dataset.case===scenario);
 $("title").textContent=title; $("legend").textContent=(scenario==="open"?"Single wave":"Median per wave")+"  ·  Lower is better";
 const interactive=scenario!=="unchanged"&&inspectable(rows);
 $("note").textContent=(interactive?"Select a dot to inspect that wave. ":"Each dot is one wave. ")+note+
  " The right column compares each mode with "+baseName+" at the same width.";
 if(["pool","delta","slots"].includes(data.study)&&scenario!=="unchanged"){
  const counts=rows.filter(r=>r.mode==="session").map(r=>r.agents+" worktrees, "+
   (r.layout_shared??0)+" of "+(r.agents*r.trials)+" compiles");
  $("note").textContent+=" Skyforge accepted a shared layout in these builds ("+counts.join(" · ")+").";
 }
 if(["checkpoint","retained","rotation","slots"].includes(data.study)&&scenario!=="unchanged"){
  const counts=rows.filter(r=>r.mode==="session").map(r=>r.agents+" worktrees, "+
   r.deferred_saves+" of "+(r.agents*r.trials)+" compiles");
  $("note").textContent+=" Skyforge deferred saving incremental state ("+counts.join(" · ")+").";
  if(data.study!=="checkpoint"){
   const sum=key=>rows.filter(r=>r.mode==="session").reduce((n,r)=>n+r[key],0).toLocaleString("en-US");
   $("note").textContent+=" Across the displayed waves, Skyforge read "+sum("borrowed_bitcode")+
    " bitcode inputs directly and used "+sum("retained_objects")+" retained object paths, including "+
    sum("new_aliases")+" newly created links. LINK chooses when to do a full link.";
   if(data.study==="rotation"){
    const kept=key=>rows.filter(r=>r.mode==="session").flatMap(r=>r.detail).reduce((n,r)=>n+r[key],0).toLocaleString("en-US");
    $("note").textContent+=" On complete saves Skyforge kept "+kept("recycled_bitcode")+" bitcode names and "+
     kept("recycled_objects")+" object names in place and moved "+kept("recycle_moved")+" fresh files.";
   }
  }else if(kind==="incremental"){
   const inputs=rows.filter(r=>r.mode==="session").reduce((n,r)=>n+r.digested_objects,0);
   $("note").textContent+=" Across the displayed waves, "+inputs.toLocaleString("en-US")+
    " temporary inputs received names based on their contents. LINK chooses when to do a full link.";
  }
 }
 $("chart").replaceChildren(); for (const body of [...$("latency").tBodies])body.remove();
 for (const n of widths){
  const g=rows.filter(r=>r.agents===n),base=g.find(r=>r.mode===baseline)[k],group=document.createElement("div");
  group.className="group";group.innerHTML="<strong>"+n+" worktrees</strong>";const body=$("latency").createTBody();
  for (const r of g){
   const [name,color]=modes[r.mode],v=r[k],row=document.createElement("div");
   row.className="row";row.style.setProperty("--color",color);
   const change=base?100*(v/base-1):null;
   const diff=r.mode===baseline?"baseline":change===null?"—":k==="wall_s"?(base/v).toFixed(2)+"×":(change>0?"+":"")+change.toFixed(1)+"%";
   row.innerHTML='<span class="name">'+name+'</span><div class="bar"><div class="fill" style="width:'+ratio(v)+'%"></div></div>'+
    '<span class="number">'+v.toFixed(unit==="MiB"?1:2)+' '+unit+'</span><span class="number '+(change<0?"up":change>0?"down":"")+'">'+diff+'</span>';
   r.waves.forEach((wave,i)=>{
    const v=wave[k];
    const active=interactive&&inspectable(g);
    const dot=document.createElement(active?"button":"span");dot.className="dot";dot.style.left=ratio(v)+"%";
    dot.title=name+" · "+n+" worktrees · "+waveName(i)+" · "+v.toFixed(3)+" "+unit;
    if(active){
     dot.setAttribute("aria-label",dot.title);dot.setAttribute("aria-controls","processes");
     dot.onclick=()=>inspectWave(n,i);
    }
    row.children[1].append(dot)
   });
   group.append(row); const tr=body.insertRow();
   const totals=["wall_s","cpu_s"].map(id=>r.waves.reduce((s,w)=>s+w[id],0).toFixed(2));
   for (const cell of [n,name,n*r.trials,...[r.p50_s,r.p95_s,r.p99_s,r.slowest_s].map(x=>x.toFixed(3)),...totals])tr.insertCell().textContent=cell;
   tr.cells[1].style.color=color
  }
  $("chart").append(group)
 }
 showPauses(interactive?rows:[]);totals();drawProcesses();
}
$("metric").onchange=draw;$("linkage").onchange=draw;$("repeats").onchange=totals;
$("study").onchange=chooseStudy;chooseStudy();
</script></body></html>"""


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("files", type=Path, nargs="+")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--collection", action="store_true", help="switch between studies without pooling runs")
    parser.add_argument("--control", choices=("cargo", "sccache"),
                        help="require only this control and Skyforge in every input file")
    args = parser.parse_args()
    args.output.write_text(render(args.files, collection=args.collection, control=args.control), encoding="utf-8")

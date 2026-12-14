"""Turn verified scaling.py runs into a self-contained, offline comparison."""
import argparse
import json
from pathlib import Path

import scaling


def compact(path):
    summary = list(scaling.summaries(path))
    with path.open(encoding="utf-8-sig") as stream:
        info, *rows = map(json.loads, stream)
    if (set(info["modes"]) != set(scaling.TARGETS) or info.get("session_options")
            or info.get("diagnostics") or info.get("host_opt_level") is not None):
        raise ValueError(f"expected the three default modes in {path}")
    if not info.get("cpu_profile") or "memory_bytes" not in info:
        raise ValueError(f"record {path} on Windows with --cpu-profile")
    config = {k: info[k] for k in ("project", "revision", "lock_sha256", "command", "rustc",
                                   "cargo", "sccache", "platform", "logical_cpus", "memory_bytes",
                                   "profile", "rounds", "psutil")}
    config["tests"] = next(r["tests_sha256"] for r in rows if r["full"])
    for group in summary:
        selected = [r for r in rows if r["scenario"] == group["scenario"] and r["mode"] == group["mode"]]
        group["waves"] = [round(r["wall_us"] / 1e6, 4) for r in selected]
        group["passed"] = next(r["tests_passed"] for r in rows if r["full"])
        group["slowest_s"] = max(t for r in selected for t in r["durations_us"]) / 1e6
        if "compiler_cpu_s" not in group:
            raise ValueError(f"record {path} on Windows with --cpu-profile")
    return config, summary, info["binaries"]


def render(paths):
    data = sorted((compact(p) for p in paths), key=lambda pair: pair[1][0]["agents"])
    config = data[0][0]
    if (any(item[0] != config for item in data)
            or len(set(item[1][0]["agents"] for item in data)) != len(data)):
        raise ValueError("different fixtures, machines, toolchains, tests or duplicate widths")
    result = dict(runs=[row for _, groups, _ in data for row in groups],
                  rebuilt=any(x[2] != data[0][2] for x in data),
                  project=config["project"], rev=config["revision"][:9], cores=config["logical_cpus"],
                  ram=round(config["memory_bytes"] / 2**30), compiler=config["rustc"].splitlines()[0],
                  command=" ".join(config["command"]), cache=config["sccache"])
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
.group{margin-top:18px;padding-top:12px;border-top:1px solid #e1e8ed}.group strong{display:block;margin-bottom:8px}
.row{display:grid;grid-template-columns:140px minmax(60px,1fr) 98px 88px;align-items:center;gap:8px;margin:9px 0}
.bar{position:relative;background:#edf2f5;height:15px;border-radius:3px}.fill{background:var(--color);height:100%;border-radius:3px}
.dot{position:absolute;width:8px;height:8px;border-radius:50%;top:3.5px;border:1.5px solid white;
background:#092738;transform:translateX(-50%);box-shadow:0 0 0 1px #0927383f}.name{color:var(--color);font-weight:630}
.number,td{font-variant-numeric:tabular-nums;text-align:right}.up{color:#00695c}.down{color:#9b4229}
.scroll{overflow-x:auto}table{border-collapse:collapse;width:100%;font-size:14px;white-space:nowrap;margin-top:14px}
th,td{border-bottom:1px solid #e1e8ed;text-align:right;padding:8px 10px}th{font-size:10px;color:#4b6473}
td:nth-child(2),th:nth-child(2){text-align:left}tbody+tbody tr:first-child{border-top:2px solid #bccbd5}
footer{line-height:1.6}#note{margin:15px 0 0;font-size:13px}label{font-size:13px}
@media(max-width:650px){main{padding:20px 12px}section{padding:15px}.row{grid-template-columns:95px 1fr 67px 58px;
font-size:12px;gap:4px}button,select{padding:8px 7px;font-size:12px}#cases{gap:4px}}
</style></head><body><main>
<header><b>Skyforge / Build measurements</b><small id="host"></small></header>
<h1>Concurrent warm builds</h1>
<p id="description"></p><code id="command"></code>
<nav><div id="cases" role="group" aria-label="Build scenario"></div>
<label>Measure <select id="metric"></select></label></nav>
<section aria-live="polite"><div class="heading"><h2 id="title"></h2><small id="legend"></small></div>
<div id="chart"></div><p id="note"></p></section>
<section><h2>Individual build latency</h2><p>Seconds from command dispatch to completion in each worktree.</p>
<div class="scroll"><table id="latency"><thead><tr><th>Worktrees</th><th>Mode</th><th>Commands</th>
<th>p50</th><th>p95</th><th>p99</th><th>Max</th></tr></thead></table></div>
<p><small>Nearest-rank percentiles pool the individual commands. With fewer than 100 commands, p99 can be the slowest sample.</small></p></section>
<footer id="details"></footer>
</main><script>
const data=__DATA__;
const $=id=>document.getElementById(id);
const formats={
 wall_s:["End-to-end wall time","s","Each dot is one wave. A wave ends when the last linked test executable is ready."],
 cpu_s:["Aggregate CPU time","s","Measured Windows Job CPU includes Cargo, compilers, linkers, helpers and the metering worker."],
 compiler_cpu_s:["Compiler CPU time","s","CPU used by observed rustc processes, including the Skyforge driver. Very short processes can escape sampling."],
 linker_cpu_s:["Linker CPU time","s","Linker CPU excludes time waiting for a link slot."],
 cargo_cpu_s:["Cargo CPU time","s","CPU of observed Cargo processes, including prepared sessions."],
 peak_private_gib:["Peak private memory","GiB","Each wave uses the highest sampled sum of private memory across live child processes."],
 peak_working_set_gib:["Peak working set","GiB","Summed working sets can count shared mappings more than once. Samples can miss brief peaks."],
 retained_private_mib:["Retained private memory","MiB","Child process memory just after completion, before idle shutdown. The benchmark keeps sessions open."],
 read_mib:["Logical reads","MiB","Transfer counts include cached and non-disk I/O."],
 write_mib:["Logical writes","MiB","Transfer counts include cached and non-disk I/O."]
};
const modes={cargo:["Cargo","#38516c"],sccache:["sccache","#9f591f"],session:["Skyforge session","#007366"]};
const cases={edit:"Edited",unchanged:"Unchanged",open:"First edit on entry"};
let scenario="edit";
const widths=[...new Set(data.runs.map(r=>r.agents))];
$("host").textContent="Windows  ·  "+data.cores+" logical CPUs  ·  "+data.ram+" GiB RAM";
$("description").textContent=data.project+" @ "+data.rev+"  /  Independent Git worktrees, synchronized starts, incremental release compilation.";
$("command").textContent=data.command;
$("details").textContent=data.compiler+"  ·  "+data.cache+". Each target was primed before measurement. The harness checked every edit and ran all "+data.runs[0].passed+" selected tests per final binary outside timing. The first edit on entry includes Skyforge session setup. Later commands reuse the prepared session.";
if (data.rebuilt) $("details").textContent+=" Skyforge was rebuilt between widths. Compare the three modes within a width.";
for (const [id,[name]] of Object.entries(formats)) $("metric").add(new Option(name,id));
for (const [id,title] of Object.entries(cases)){
 const button=document.createElement("button"); button.textContent=title;button.dataset.case=id;
 button.onclick=()=>{scenario=id;draw()};$("cases").append(button)
}
function draw(){
 const k=$("metric").value,[title,unit,note]=formats[k],rows=data.runs.filter(r=>r.scenario===scenario);
 const top=Math.max(0.001,...rows.map(r=>k==="wall_s"?Math.max(...r.waves):r[k]));
 const ratio=x=>Math.min(100,100*x/top);
 for(const b of $("cases").children)b.setAttribute("aria-pressed",b.dataset.case===scenario);
 $("title").textContent=title; $("legend").textContent=(scenario==="open"?"Single wave":"Median per wave")+"  ·  Lower is better";
 $("note").textContent=note+" The right column compares each mode with Cargo at the same width.";
 $("chart").replaceChildren(); for (const body of [...$("latency").tBodies])body.remove();
 for (const n of widths){
  const g=rows.filter(r=>r.agents===n),base=g.find(r=>r.mode==="cargo")[k],group=document.createElement("div");
  group.className="group";group.innerHTML="<strong>"+n+" worktrees</strong>";const body=$("latency").createTBody();
  for (const r of g){
   const [name,color]=modes[r.mode],v=r[k],row=document.createElement("div");
   row.className="row";row.style.setProperty("--color",color);
   const change=base?100*(v/base-1):null;
   const diff=r.mode==="cargo"?"baseline":change===null?"—":k==="wall_s"?(base/v).toFixed(2)+"×":(change>0?"+":"")+change.toFixed(1)+"%";
   row.innerHTML='<span class="name">'+name+'</span><div class="bar"><div class="fill" style="width:'+ratio(v)+'%"></div></div>'+
    '<span class="number">'+v.toFixed(unit==="MiB"?1:2)+' '+unit+'</span><span class="number '+(change<0?"up":change>0?"down":"")+'">'+diff+'</span>';
   if(k==="wall_s")r.waves.forEach((v,i)=>{
    let dot=document.createElement("span");dot.className="dot";dot.style.left=ratio(v)+"%";
    dot.title="Wave "+(i+1)+" · "+v.toFixed(3)+" s";row.children[1].append(dot)
   });
   group.append(row); const tr=body.insertRow();
   for (const cell of [n,name,n*r.trials,...[r.p50_s,r.p95_s,r.p99_s,r.slowest_s].map(x=>x.toFixed(3))])tr.insertCell().textContent=cell;
   tr.cells[1].style.color=color
  }
  $("chart").append(group)
 }
}
$("metric").onchange=draw;draw();
</script></body></html>"""


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("files", type=Path, nargs="+")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.write_text(render(args.files), encoding="utf-8")

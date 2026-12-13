"""Optional rustc diagnostic. Only generated local code runs with unstable flags."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time


def probe(root, relative):
    cache = root / "history"
    trees = [root / "base", root / "copy"]
    mappings = [f"--remap-path-prefix={tree}=/skyforge/src" for tree in trees]
    previous = set()
    for wave, tree in enumerate([*trees, trees[1]]):
        tree.mkdir(exist_ok=True)
        (tree / "out").mkdir(exist_ok=True)
        modules = []
        for i in range(12):
            modules.append(f"mod m{i};")
            (tree / f"m{i}.rs").write_text(
                f"#[inline(never)] fn foo(x:u64)->u64{{x*{i}}}\n"
                "#[test] fn test(){std::hint::black_box(foo(1));}", encoding="utf-8")
        (tree / "lib.rs").write_text("\n".join(modules) + """
mod value;
#[test] fn local() {
    assert_eq!(value::n().to_string(), std::fs::read_to_string("expected").unwrap());
    assert_eq!(std::path::Path::new(env!("CARGO_MANIFEST_DIR")), std::env::current_dir().unwrap());
}
""", encoding="utf-8")
        (tree / "value.rs").write_text(f"pub fn n()->u32{{{wave}}}", encoding="ascii")
        (tree / "expected").write_text(str(wave), encoding="ascii")
        cmd = ["rustc", "lib.rs", "--test", "--edition=2021", "--crate-name", "probe",
               "-Copt-level=3", "-Clto=off", "-Ccodegen-units=32", f"-Cincremental={cache}",
               "--out-dir", "out" if relative else str(tree / "out"), *mappings,
               "-Zincremental-info", "-Ztime-passes"]
        if wave:
            cmd.append("-Zassert-incr-state=loaded")
        env = dict(os.environ, CARGO_MANIFEST_DIR=str(tree), RUSTC_BOOTSTRAP="probe")
        start = time.perf_counter_ns()
        result = subprocess.run(cmd, env=env, cwd=tree, stderr=subprocess.PIPE,
                                encoding="utf-8", errors="replace")
        elapsed = (time.perf_counter_ns() - start) // 1000
        if result.returncode:
            raise RuntimeError(result.stderr)
        exe = tree / "out" / ("probe.exe" if os.name == "nt" else "probe")
        subprocess.run([exe, "--quiet"], cwd=tree, check=True, stdout=subprocess.PIPE)
        session = max(cache.glob("*/s-*/dep-graph.bin")).parent
        objects = {p.stat().st_ino for p in session.iterdir() if p.suffix in (".o", ".obj")}
        if not objects or 0 in objects:
            raise RuntimeError("missing object file identities")
        timings = [line for line in result.stderr.splitlines()
                   if line.endswith(("codegen_crate", "LLVM_passes", "link_binary",
                                     "expand_crate", "monomorphization_collector_graph_walk"))
                   or "files hard-linked" in line]
        print(json.dumps(dict(relative=relative, wave=wave, asserted_loaded=bool(wave),
                              wall_us=elapsed, objects=len(objects),
                              retained=len(objects & previous), diagnostics=timings)))
        previous = objects


if __name__ == "__main__":
    for relative in (False, True):
        with tempfile.TemporaryDirectory(prefix="sf-probe-") as directory:
            probe(Path(directory).resolve(), relative)

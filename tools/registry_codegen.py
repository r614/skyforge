"""Probe registry CGU reuse with private extern paths and changing macro inputs."""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from time import perf_counter_ns

import benchmark
from rustc import STABLE, SUFFIX
from session_bench import DRIVER


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--driver", type=Path, default=DRIVER)
    args = parser.parse_args()
    driver = args.driver.resolve()
    env = benchmark.environment(STABLE)
    lib = Path(benchmark.output(env, "rustc", "--print", "sysroot")) / "lib"
    if os.name != "nt":
        variable = "DYLD_LIBRARY_PATH" if os.uname().sysname == "Darwin" else "LD_LIBRARY_PATH"
        env[variable] = os.pathsep.join(filter(None, [str(lib), env.get(variable)]))
    if benchmark.output(env, driver, "-vV") != benchmark.output(env, "rustc", "-vV"):
        raise RuntimeError("expected matching driver")
    with tempfile.TemporaryDirectory(prefix="sf-registry-") as tmp:
        root = Path(tmp).resolve()

        def run(*cmd, child=env):
            result = subprocess.run(cmd, cwd=root, env=child, capture_output=True,
                                    text=True, encoding="utf8", errors="replace", timeout=120)
            if result.returncode:
                raise RuntimeError(result.stderr)
            return result

        (root / "derive.rs").write_text("""
extern crate proc_macro;
#[proc_macro]
pub fn stamp(_: proc_macro::TokenStream) -> proc_macro::TokenStream {
    let value = std::fs::read_to_string("input").unwrap();
    let out = std::path::PathBuf::from(std::env::var_os("OUT_DIR").unwrap());
    std::fs::write(out.join("observed"), &value).unwrap();
    value.parse().unwrap()
}
""", encoding="ascii")
        flags = ["rustc", "--crate-type=proc-macro", "--crate-name=generator", "derive.rs"]
        dylib = run(*flags, "--print=file-names").stdout.strip()
        run(*flags)
        source = "pub fn stamp() -> u32 { generator::stamp!() }\n"
        for i in range(48):
            source += f"pub mod unit{i} {{\n"
            for j in range(24):
                source += (f"#[inline(never)] pub fn f{j}(x:u32) -> u32 {{ "
                           f"x.rotate_left({j}).wrapping_add({i * 257 + j}) }}\n")
            source += "}\n"
        (root / "lib.rs").write_text(source, encoding="ascii")
        (root / "main.rs").write_text("""
fn main() { println!("{}", probe::stamp()); }
""", encoding="ascii")
        previous = {}
        for step, (dest, value) in enumerate([("one", 11), ("two", 11), ("two", 11), ("two", 12)]):
            out = root / dest
            out.mkdir(exist_ok=True)
            generated = root / f"generated{step}"
            generated.mkdir()
            shutil.copyfile(root / dylib, generated / dylib)
            (root / "input").write_text(str(value), encoding="ascii")
            child = dict(env, SKYFORGE_TRACE="1", OUT_DIR=str(generated))
            start = perf_counter_ns()
            compiled = run(driver, "--edition=2021", "--crate-name", "probe", "--crate-type", "lib",
                           "lib.rs", "--extern", f"generator={generated / dylib}", "--out-dir", out,
                           "-L", f"dependency={generated}",
                           "--emit=dep-info,metadata,link", "-Copt-level=3", "-Ccodegen-units=16",
                           "-Cembed-bitcode=no", "-Cincremental=state", child=child)
            elapsed = (perf_counter_ns() - start) // 1000
            if (generated / "observed").read_text() != str(value):
                raise RuntimeError("missing procedural macro side effect")
            counts = dict((k, int(v)) for k, v in re.findall(
                r"\b(prior_sessions|previous_products|cgus|green_cgus|current_products)=(\d+)",
                compiled.stderr))
            if "green_cgus" not in counts:
                raise RuntimeError(compiled.stderr)
            # A recomputed node can still be green. Hold each previous inode
            # open through rustc GC and check actual object file identities.
            products = {p.name: p for p in root.glob("state/*/s-*/*.o")}
            if len(products) != counts["cgus"]:
                raise RuntimeError("expected one native object per codegen unit")
            counts["reused_objects"] = sum(name in previous and p.samefile(previous[name])
                                           for name, p in products.items())
            previous = {name: generated / name for name in products}
            for name, p in products.items():
                os.link(p, previous[name])
            binary = root / ("consumer" + SUFFIX)
            run("rustc", "--edition=2021", "main.rs", "--extern", f"probe={out / 'libprobe.rlib'}",
                f"-Ldependency={generated}", "-o", binary)
            if run(binary).stdout.strip() != str(value):
                raise RuntimeError("stale macro output")
            print(json.dumps(dict(step=step, output=dest, value=value, wall_us=elapsed, **counts)))


if __name__ == "__main__":
    main()

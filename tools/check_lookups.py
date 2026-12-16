"""Exercise per-compiler metadata lookups across real upstream crate changes."""
from pathlib import Path
import subprocess
import tempfile

import benchmark
from build_experiment import DEST
from rustc import ROOT, STABLE
from scaling import TABLE_FIELDS, check_tables, measurement


def lookup_test(root):
    env = benchmark.environment(STABLE)
    driver = DEST / "skyforge-rustc.exe"
    count = 16
    seen = []

    def compile_crate(command, child=env, missing=False):
        result = subprocess.run(command, env=child, cwd=root, capture_output=True, text=True, timeout=90)
        if missing:
            if result.returncode == 0 or "E0425" not in result.stderr:
                raise RuntimeError(f"expected a missing foreign function\n{result.stderr[-1500:]}")
        elif result.returncode:
            raise RuntimeError(result.stderr[-2400:])
        return result.stderr

    def dependency(label, base, *, reverse=False, missing=False):
        folder = root / label
        folder.mkdir(exist_ok=True)
        path = folder / "libupstream.rlib"
        order = list(range(count))
        if reverse:
            order.reverse()
        for i in order:
            op = "gone" if i == 3 and missing else "take"
            module = (f"#[inline] pub fn {op}(x: u32) -> u32 {{ x + {base+i} }}\n"
                      f"#[macro_export] macro_rules! add_{i} {{ ($x:expr) => {{ $crate::m{i}::take($x) }} }}")
            (folder / f"m{i}.rs").write_text(module, encoding="ascii")
        lib = folder / "lib.rs"
        lib.write_text("".join(f"pub mod m{i};\n" for i in order), encoding="ascii")
        # Same upstream crate name, different stable crate IDs.
        compile_crate(["rustc", "--edition=2021", "--crate-name", "upstream", "--crate-type", "rlib",
                       "-O", f"-Cmetadata={label}", lib, "-o", path])
        return path, base

    left = dependency("west", 100)
    right = dependency("east", 200)

    def build(edit, mode, *, alias="a", swap=False, missing=False):
        child = dict(env, SKYFORGE_TRACE="1")
        if mode:
            child["SKYFORGE_LOOKUPS"] = mode
        lines = [
            f"#[inline(never)] fn f{i}() -> u32 {{ {alias}::add_{i}!(1) + b::add_{i}!(2) }}"
            for i in range(count)
        ]
        terms = "+".join(f"f{i}()" for i in range(count))
        lines.append(f"fn changed()->u32 {{ {edit} }}")
        lines.append('#[test] fn check() { assert_eq!(std::env::var("EXPECTED").unwrap(), ('
                     + terms + '+changed()).to_string()); }')
        (root / "consumer.rs").write_text("\n".join(lines), encoding="ascii")
        libs = [(alias, left), ("b", right)]
        if swap:
            libs.reverse()
        flags = [arg for name, (path, _) in libs for arg in ("--extern", f"{name}={path}")]
        output = compile_crate([driver if mode else "rustc", "--test", "--edition=2021", "-O",
                                f"-Cincremental={root / 'inc'}", "consumer.rs", *flags], child, missing)
        if missing:
            return
        expected = sum(left[1] + right[1] + 3 + 2*i for i in range(count)) + edit
        subprocess.run([root / "consumer.exe"], env=dict(env, EXPECTED=str(expected)), cwd=root,
                       stdout=subprocess.PIPE, check=True, timeout=30)
        if mode:
            sample = measurement(output, *TABLE_FIELDS["lookups"])
            if sample is None:
                raise RuntimeError(f"missing {mode} lookup counts\n{output[-1500:]}")
            check_tables("lookups", [sample], 1, mode)
            seen.append((mode, sample))

    build(1, "control")
    build(2, "verify")
    build(3, "reuse")
    left = dependency("west", 300, reverse=True)
    build(4, "verify", swap=True)
    build(5, "reuse", alias="renamed")
    right = dependency("east", 400, missing=True)
    build(6, "reuse", missing=True)
    right = dependency("east", 500, reverse=True)
    build(7, "verify")
    build(8, "reuse")
    build(9, None)
    for mode in ("verify", "reuse"):
        hits = sum(row["defpath_hits"] for item, row in seen if item == mode)
        slots = sum(row["import_saved_slots"] for item, row in seen if item == mode)
        if not hits or not slots:
            raise RuntimeError(f"missing foreign definition or import hits for {mode}: {seen}")
        print(f"Checked {mode} with {hits} repeated definitions and {slots} repeated source slots")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(dir=ROOT / "target", prefix="lookups-") as tmp:
        lookup_test(Path(tmp))

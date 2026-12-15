"""Exercise the two opt-in rustc lowering walks in a disposable history."""
import json
import subprocess

import benchmark
from build_experiment import DEST
from rustc import STABLE


CASE = """
#![allow(dead_code)]
macro_rules! define { () => { fn from_macro() -> u32 { include!("value.in") } }; }
unsafe extern "C" { fn unused_foreign(x: u32) -> u32; }
trait Read {
    fn offset(&self) -> u32 { fn local() -> u32 { 3 } local() }
    fn read(&self) -> u32;
}
#[derive(Clone)]
struct Tag;
impl Read for Tag {
    fn read(&self) -> u32 {
        let outer = move || {
            define!();
            let inner = || from_macro();
            inner()
        };
        self.offset() + outer()
    }
}
impl Tag { fn add(x: u32) -> u32 { x + 2 } }
#[test]
fn check() {
    use std::future::Future;
    use std::task::{Context, Poll, Waker};
    let mut cx = Context::from_waker(Waker::noop());
    let f = async move {
        fn nested(x: u32) -> u32 { x + 1 }
        let g = async |n| Tag::add(n);
        g(nested(Tag.read())).await
    };
    let expected: u32 = std::env::var("EXPECTED").unwrap().parse().unwrap();
    assert_eq!(std::pin::pin!(f).poll(&mut cx), Poll::Ready(expected));
}
"""

# Test-only use of the pin's experimental move(expr) syntax. Its finder
# must run even when the enclosing closure has no occurrences of its own.
EXPLICIT = """
#![feature(move_expr)]
#![allow(incomplete_features)]
#[test]
fn check() {
    let outer = || {
        let mut value = 5u32;
        let inner = || move(value + 1);
        value += 2;
        assert_eq!(inner(), 6);
        value
    };
    assert_eq!(outer(), 7);
}
"""


def _row(stderr, prefix, enabled):
    rows = [line.split()[2:] for line in stderr.splitlines()
            if line.startswith("skyforge: measurements " + prefix + "_")]
    if len(rows) != int(enabled):
        raise RuntimeError(f"unexpected {prefix} measurements {rows}")
    if not rows:
        return {}
    fields = dict(field.split("=") for field in rows[0])
    return {k: int(v) for k, v in fields.items()}


def test_leaf(root):
    work = root / "leaf"
    work.mkdir()
    env = dict(benchmark.environment(STABLE), SKYFORGE_TRACE="1")
    driver = DEST / "skyforge-rustc.exe"
    flags = ["case.rs", "--edition=2021", "--error-format=json", "--test", "-Cincremental=cache"]

    def build(index=None, move=None, *, stock=False, args=flags, explicit=False):
        child = env.copy()
        if index:
            child["SKYFORGE_LEAF_INDEX"] = index
        if move:
            child["SKYFORGE_MOVE_SCAN"] = move
        if explicit:
            child["RUSTC_BOOTSTRAP"] = "case"
            args = [*args, "--crate-name", "case"]
        return subprocess.run(["rustc" if stock else driver, *args], cwd=work, env=child,
                              text=True, capture_output=True, encoding="utf-8", errors="replace")

    def check(result, index=None, move=None, *, expected=None, explicit=False):
        if result.returncode:
            raise RuntimeError(result.stderr[-2200:])
        leaf = _row(result.stderr, "leaf", bool(index))
        scan = _row(result.stderr, "move", bool(move))
        if leaf:
            n = leaf["leaf_candidates"]
            verified = n if index == "verify" else 0
            if not (0 < n <= leaf["leaf_walks"] and leaf["leaf_complete"] == 1
                    and leaf["leaf_verified"] == leaf["leaf_replayed"] == verified
                    and leaf["leaf_skipped"] == n - verified and leaf["leaf_index_ns"] >= 0):
                raise RuntimeError(f"leaf index lost coverage {leaf}")
        if scan:
            n = scan["move_candidates"]
            verified = n if move == "verify" else 0
            if not (0 < n <= scan["move_scans"] and scan["move_verified"] == verified
                    and scan["move_skipped"] == n - verified and scan["move_scan_ns"] >= 0
                    and (not explicit or n < scan["move_scans"])):
                raise RuntimeError(f"move scan lost coverage {scan}")
        if expected is not None or explicit:
            output = subprocess.check_output([work / "case.exe", "--exact", "check"], cwd=work,
                                             env=dict(env, EXPECTED=str(expected)), text=True)
            if "1 passed" not in output:
                raise RuntimeError(output)

    (work / "case.rs").write_text(CASE, encoding="ascii")
    edit = work / "value.in"
    for value, (index, move) in enumerate([(None, None), ("verify", None), (None, "reuse"),
                                           ("verify", "verify"), ("reuse", "reuse")], 1):
        # Change the set of nested owners under a macro and closure on every edit.
        expr = f"{{ const fn nested() -> u32 {{ {value} }} nested() }}" if value % 2 else str(value)
        edit.write_text(expr, encoding="ascii")
        check(build(index, move, stock=value == 1), index, move, expected=value + 6)

    # Both switches must be inert outside incremental tests.
    check(build("reuse", "reuse", args=flags[:-1] + ["--emit=metadata"]))
    check(build("reuse", "reuse", args=flags[:3] + ["--crate-type=lib", "--emit=metadata", flags[-1]]))

    edit.write_text('"wrong"', encoding="ascii")
    for mode in (None, "verify", "reuse"):
        result = build(mode, mode, stock=mode is None)
        messages = (json.loads(s) for s in result.stderr.splitlines() if s.startswith("{"))
        errors = [m["rendered"] for m in messages if m.get("level") == "error" and m.get("code")]
        if result.returncode != 1 or not any("E0308" in line for line in errors):
            raise RuntimeError(result.stderr[-2200:])
        if mode is None:
            reference = errors
        elif errors != reference:
            raise RuntimeError(f"changed error spans {errors} vs {reference}")

    (work / "case.rs").write_text(EXPLICIT, encoding="ascii")
    for mode in (None, "verify", "reuse"):
        check(build(mode, mode, stock=mode is None, explicit=True), mode, mode, explicit=True)
    print("Verified nested syntax owners, closure scans, explicit moves and diagnostics against rustc")

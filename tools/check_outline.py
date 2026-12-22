"""Check the opt-in inlining policy with a stock consumer and optional runtime control."""
import argparse
import json
from pathlib import Path
import shutil
import subprocess
import tempfile

from check_persistent import FOLDER, SUFFIX, cargo, environment, products, run
from profile_edit import limit_cpus, numbers

API = r"""
#![no_std]
#![deny(warnings)]
pub trait Number { fn read(self) -> u32; }
macro_rules! impl_number {
    ($ty:ty) => {
        impl Number for $ty {
            #[inline]
            fn read(self) -> u32 {
                let v = u32::from(self);
                let w = v + 2;
                w
            }
        }
    };
}
impl_number!(u8);

#[inline]
pub fn adjust(x: u32) -> u32 {
    let next = x.wrapping_add(AMOUNT);
    let shifted = next.rotate_left(1);
    shifted
}
pub fn fold<T: Number>(input: T) -> u32 {
    let v = input.read();
    let w = adjust(v);
    w OP 5
}

// None of the following may be selected.
#[inline(always)]
pub fn always(x: u32) -> u32 { let y = x + 1; let z = y + x; z }
#[inline(never)]
pub fn never(x: u32) -> u32 { let y = x + 1; let z = y + x; z }
#[inline]
pub fn short(x: u32) -> u32 { let y = x + 1; y }
#[inline]
pub const fn constant(x: u32) -> u32 { let y = x + 1; let z = y + x; z }
#[track_caller]
#[inline]
pub fn tracked(x: u32) -> u32 { let y = x + 1; let z = y + x; z }
#[inline]
pub unsafe fn unchecked(x: u32) -> u32 { let y = x + 1; let z = y + x; z }
#[inline]
pub extern "C" fn foreign(x: u32) -> u32 { let y = x + 1; let z = y + x; z }
#[inline]
pub async fn future(x: u32) -> u32 { let y = x + 1; let z = y + x; z }
pub fn ordinary(x: u32) -> u32 { let y = x + 1; let z = y + x; z }
pub fn borrowed<'a>(v: &'a u32) -> u32 { let y = *v + 1; let z = y + *v; z }
"""

CONSUMER = r"""
use api::*;
const CONST_VALUE: u32 = constant(3);
fn main() {
    let mut args = std::env::args().skip(1);
    let amount: u32 = args.next().unwrap().parse().unwrap();
    let op = args.next().unwrap();
    for n in 0..=255u8 {
        let twice = (u32::from(n) + 2 + amount) * 2;
        assert_eq!(fold(n), match op.as_str() {
            "^" => twice ^ 5, "+" => twice + 5, _ => panic!(),
        });
    }
    assert_eq!(short(3), 4);
    assert_eq!(CONST_VALUE, 7);
    assert_eq!([always(3), never(3), tracked(3), unsafe { unchecked(3) },
                foreign(3), ordinary(3), borrowed(&3)], [7; 7]);
    drop(future(3));
}
"""

MARKER = "-Cmetadata=skyforge_outline_v1"
HASH = "-Cmetadata=0123456789abcdef"


def direct(root, driver, rustc, env):
    root.mkdir()
    (root / "consumer.rs").write_text(CONSUMER)
    path = root / "api.rs"
    for mode in ("normal", "outline"):
        tree = root / mode
        tree.mkdir()
        base = [driver, "../api.rs", "--edition=2021", "--crate-type=rlib",
                "-Copt-level=3", "-Cincremental=lib-inc"]
        cmd = [*base, *([MARKER] if mode == "outline" else []), HASH]
        history = {}
        for step, (amount, op) in enumerate(((1, "^"), (2, "^"), (2, "+"), (1, "^"))):
            source = API.replace("AMOUNT", str(amount)).replace("OP", op)
            path.write_text(source)
            _, log = run(cmd, tree, env)
            count = sum(numbers(log, "outlined"))
            if step == 0:
                assert count == (3 if mode == "outline" else 0), log[-2600:]
            run([rustc, "../consumer.rs", "--edition=2021", "-Cincremental=consumer-inc",
                 "-Copt-level=3", "--extern", "api=libapi.rlib"], tree, env)
            run([tree / ("consumer" + SUFFIX), str(amount), op], tree, env)
            unit, = (tree / "consumer-inc").glob("consumer-*")
            current = {k: v for k, v in products(unit).items() if k.endswith(".o")}
            retained = sum(v == history.get(k) for k, v in current.items())
            assert current
            if mode == "outline" and step == 1:
                assert retained == len(current), (retained, len(current))
            print(json.dumps(dict(mode=mode, step=step, objects=len(current),
                                  retained=retained, outlined=count)))
            history = current
        path.write_text(source.replace("w ^ 5", "w ^ missing"))
        for check in (cmd, [rustc, *base[1:-1]]):
            _, log = run(check, tree, env, success=False)
            assert "E0425" in log, log
        print(json.dumps(dict(mode=mode, error="E0425")))


RUNTIME = r"""
use std::{hint::black_box, time::Instant};
fn main() {
    let mut buf = itoa::Buffer::new();
    for i in 0..1024u64 {
        let n = i.wrapping_mul(73816092567359643);
        assert_eq!(buf.format(n), n.to_string());
        assert_eq!(buf.format(n as i32), (n as i32).to_string());
    }
    let start = Instant::now();
    let mut bytes = 0usize;
    for i in 0..262144u64 {
        let n = black_box(i.wrapping_mul(73816092567359643));
        bytes += black_box(buf.format(n)).len();
        bytes += black_box(buf.format(n as i32)).len();
    }
    println!("{} {}", start.elapsed().as_nanos(), bytes);
}
"""


def runtime(root, driver, rustc, env, fixture):
    import scaling
    _, project, _, _ = scaling.load(fixture, scaling.environment(fixture))
    assert project == scaling.oss.PROJECTS["itoa"]
    root.mkdir()
    # The original upstream source, with no benchmark branch.
    shutil.copytree(fixture / "base/src", root / "src")
    (root / "main.rs").write_text(RUNTIME)
    paths = {}
    for mode in ("normal", "outline"):
        tree = root / mode
        tree.mkdir()
        _, trace = run([driver, "../src/lib.rs", "--edition=2018", "--crate-type=rlib",
                        "--crate-name=itoa", "-Copt-level=3", "-Cincremental=lib-inc",
                        *([MARKER] if mode == "outline" else []), HASH], tree, env)
        assert bool(numbers(trace, "outlined")) == (mode == "outline"), trace
        run([rustc, "../main.rs", "--edition=2021", "-Cincremental=consumer-inc",
             "-Copt-level=3", "--extern", "itoa=libitoa.rlib"], tree, env)
        paths[mode] = tree / ("main" + SUFFIX)
    expected = None
    for n in range(9):
        for mode in (paths if n % 2 else reversed(paths)):
            ns, size = map(int, subprocess.check_output([paths[mode]], cwd=root, env=env,
                                                       timeout=10, text=True).split())
            if expected is None:
                expected = size
            assert size == expected
            if n:
                print(json.dumps(dict(mode=mode, round=n, format_calls=524288,
                                      ns=ns, bytes=size, image=paths[mode].stat().st_size)))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--driver", type=Path, default=FOLDER / ("skyforge-rustc" + SUFFIX))
    parser.add_argument("--cpus", type=int, nargs="+")
    parser.add_argument("--itoa", type=Path, help="also time formatting with the unedited pinned library")
    args = parser.parse_args()
    limit_cpus(args.cpus)
    settings = dict(environment(), SKYFORGE_BACKEND_JOBS="1", SKYFORGE_SESSION_DRIVER="1")
    compiler = cargo(settings).with_name("rustc" + SUFFIX)
    engine = args.driver.resolve(strict=True)
    with tempfile.TemporaryDirectory() as directory:
        base = Path(directory)
        direct(base / "direct", engine, compiler, settings)
        if args.itoa:
            runtime(base / "runtime", engine, compiler, settings, args.itoa.resolve())

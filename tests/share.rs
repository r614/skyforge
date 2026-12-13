//! Exercise real Git checkouts and Cargo binaries. No mocked compiler.
use std::{
    env, fs,
    net::TcpListener,
    path::{Path, PathBuf},
    process::{Command, Output, Stdio},
    time::{Duration, Instant},
};

const BIN: &str = env!("CARGO_BIN_EXE_cargo-skyforge");
struct Fixture {
    root: PathBuf,
    trees: Vec<PathBuf>,
    port: String,
}
fn git(cwd: &Path, args: &[&str]) {
    let o = Command::new("git")
        .current_dir(cwd)
        .args(args)
        .output()
        .unwrap();
    success(o);
}
fn success(out: Output) -> String {
    let msg = format!(
        "{}\n{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr)
    );
    assert!(out.status.success(), "{msg}");
    msg
}

impl Fixture {
    fn new(modules: usize, agents: usize) -> Self {
        let port = TcpListener::bind(("127.0.0.1", 0))
            .unwrap()
            .local_addr()
            .unwrap()
            .port()
            .to_string();
        let root = env::temp_dir().join(format!("shared rust {} {port}", std::process::id()));
        fs::create_dir(&root).unwrap();
        // Use Git's own absolute spelling, including macOS /private/tmp.
        git(&root, &["init", "-q", "base"]);
        let base = root.join("base");
        let path = success(
            Command::new("git")
                .current_dir(&base)
                .args(["rev-parse", "--show-toplevel"])
                .output()
                .unwrap(),
        );
        let base = PathBuf::from(path.lines().next().unwrap())
            .components()
            .collect::<PathBuf>();
        let trees = std::iter::once(base.clone())
            .chain((0..agents).map(|i| base.parent().unwrap().join(format!("agent {i}"))))
            .collect();
        fs::write(base.join("Cargo.toml"),"[package]\nname='example'\nversion='0.1.0'\nedition='2021'\n[workspace]\n[features]\nalt=[]\n[profile.release]\nincremental=true\ncodegen-units=64\n").unwrap();
        fs::create_dir(base.join("src")).unwrap();
        let mut lib = String::from(
            r#"
mod input;
#[test] fn local(){
 let dir=std::env::current_dir().unwrap();
 assert_eq!(std::path::Path::new(env!("CARGO_MANIFEST_DIR")),dir);
 let expected=std::fs::read_to_string(dir.join("expected")).unwrap();
 assert_eq!(input::value(),expected.trim().parse::<u64>().unwrap());
 assert_eq!(cfg!(feature="alt"),std::env::var_os("EXPECT_ALT").is_some());
}
"#,
        );
        for i in 0..modules {
            lib.push_str(&format!("mod m{i};\n"));
            let mut m = String::new();
            for j in 0..32 {
                m.push_str(&format!("#[inline(never)] pub fn f{j}(mut x:u64)->u64{{for _ in 0..{}{{x=x.wrapping_mul({}).rotate_left({})^123;}}x}}\n",j+2,i+13,j+1));
            }
            m.push_str("#[test] fn exercise(){");
            for j in 0..32 {
                m.push_str(&format!("std::hint::black_box(f{j}(123));"));
            }
            m.push('}');
            fs::write(base.join(format!("src/m{i}.rs")), m).unwrap();
        }
        fs::write(base.join("src/lib.rs"), lib).unwrap();
        Self::edit(&base, 0);
        git(&base, &["add", "."]);
        git(
            &base,
            &[
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.org",
                "-c",
                "commit.gpgsign=false",
                "commit",
                "-qm",
                "seed",
            ],
        );
        Self { root, trees, port }
    }
    fn edit(dir: &Path, n: usize) {
        fs::write(
            dir.join("src/input.rs"),
            format!("pub fn value()->u64{{{n}}}\n"),
        )
        .unwrap();
        fs::write(dir.join("expected"), n.to_string()).unwrap();
    }
    fn checkout(&self) {
        for (i, t) in self.trees.iter().enumerate().skip(1) {
            git(
                &self.trees[0],
                &["worktree", "add", "-q", "--detach", t.to_str().unwrap()],
            );
            Self::edit(t, i);
        }
    }
    fn cmd(&self, i: usize) -> Command {
        let mut c = Command::new(BIN);
        for key in [
            "CARGO_TARGET_DIR",
            "CARGO_BUILD_BUILD_DIR",
            "RUSTC_WRAPPER",
            "RUSTC_WORKSPACE_WRAPPER",
            "SKYFORGE_INNER_WRAPPER",
            "SKYFORGE_IN_COMPILER",
            "SKYFORGE_SHARE",
            "SKYFORGE_INTERNAL_STORE",
            "SKYFORGE_INTERNAL_ROOTS",
            "SKYFORGE_INTERNAL_SOURCE",
            "EXPECT_ALT",
        ] {
            c.env_remove(key);
        }
        c.arg("skyforge")
            .current_dir(&self.trees[i])
            .env("SKYFORGE_PORT", &self.port)
            .env("SKYFORGE_JOBS", "8")
            .env("SKYFORGE_LINK_JOBS", "8")
            .env("SKYFORGE_TRACE", "1")
            .env("SKYFORGE_WORKTREES", env::join_paths(&self.trees).unwrap());
        c
    }
    fn build(&self, i: usize, shared: bool) -> Command {
        let mut cmd = self.cmd(i);
        if shared {
            cmd.arg("share");
        }
        cmd.args(["test", "--offline", "--release", "--lib"])
            .env("CARGO_INCREMENTAL", "1")
            .stdout(Stdio::piped())
            .stderr(Stdio::piped());
        cmd
    }
    fn wave(&self, shared: bool) -> (Duration, Vec<String>) {
        let start = Instant::now();
        let children: Vec<_> = (1..self.trees.len())
            .map(|i| self.build(i, shared).spawn().unwrap())
            .collect();
        let outputs = children
            .into_iter()
            .map(|c| success(c.wait_with_output().unwrap()))
            .collect();
        (start.elapsed(), outputs)
    }
    fn stats(&self) -> String {
        success(self.cmd(0).arg("stats").output().unwrap())
    }
}
impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.root);
    }
}

#[test]
fn incremental_history_across_new_worktrees() {
    let f = Fixture::new(2, 2);
    let base = success(f.build(0, true).output().unwrap());
    assert!(base.contains("skyforge: cold"), "{base}");
    f.checkout();
    let (_, outputs) = f.wave(true);
    for output in outputs {
        assert!(output.contains("skyforge: candidate"), "{output}");
        assert!(output.contains("3 passed"), "{output}");
    }
    let stats = f.stats();
    assert!(
        stats.contains("histories=1 ") && !stats.contains("sessions=0 "),
        "{stats}"
    );
    // Incompatible feature sets must not evict the baseline.
    let alt = success(
        f.build(1, true)
            .args(["--features", "alt"])
            .env("EXPECT_ALT", "1")
            .output()
            .unwrap(),
    );
    assert!(alt.contains("skyforge: cold"), "{alt}");
    assert!(f.stats().contains("histories=2 "));
    let t = &f.trees[2];
    fs::write(t.join("src/input.rs"), "pub fn value()->u64{false}").unwrap();
    let failed = f.build(2, true).output().unwrap();
    assert!(!failed.status.success());
    assert!(String::from_utf8_lossy(&failed.stderr).contains("E0308"));
    Fixture::edit(t, 876);
    let fixed = success(f.build(2, true).output().unwrap());
    assert!(fixed.contains("skyforge: candidate"), "{fixed}");
    // Independent cold builds must agree on each tree's own runtime oracle.
    f.wave(false);
}
#[test]
fn cold_fanout() {
    let f = Fixture::new(2, 3);
    f.checkout();
    let (_, outputs) = f.wave(true);
    assert_eq!(
        outputs
            .iter()
            .filter(|s| s.contains("skyforge: cold"))
            .count(),
        1,
        "{outputs:?}"
    );
    assert_eq!(
        outputs
            .iter()
            .filter(|s| s.contains("skyforge: candidate"))
            .count(),
        2
    );
}

// cargo test --test share -- --ignored --nocapture
#[test]
#[ignore = "benchmark with real parallel release builds"]
fn benchmark() {
    let f = Fixture::new(48, 3);
    f.checkout();
    let start = Instant::now();
    success(f.build(0, true).output().unwrap());
    println!("baseline {:?}", start.elapsed());
    for shared in [false, true, true, false, false, true] {
        for t in &f.trees[1..] {
            if t.join("target").exists() {
                fs::remove_dir_all(t.join("target")).unwrap();
            }
        }
        let (duration, outputs) = f.wave(shared);
        assert!(outputs.iter().all(|o| o.contains("49 passed")));
        println!("shared={shared} elapsed={duration:?}");
    }
    println!("{}", f.stats());
}

#[test]
fn generated_inputs_and_path_dependencies_are_private() {
    let f = Fixture::new(1, 2);
    let base = &f.trees[0];
    let manifest = base.join("Cargo.toml");
    fs::write(
        &manifest,
        format!(
            "{}\n[dependencies]\nchild={{path='child'}}\n",
            fs::read_to_string(&manifest).unwrap()
        ),
    )
    .unwrap();
    fs::create_dir_all(base.join("child/src")).unwrap();
    fs::write(
        base.join("child/Cargo.toml"),
        "[package]\nname='child'\nversion='0.1.0'\nedition='2021'\n",
    )
    .unwrap();
    fs::write(base.join("child/src/lib.rs"), "pub fn read()->usize{0}").unwrap();
    fs::write(
        base.join("build.rs"),
        r#"
fn main() {
    println!("cargo:rerun-if-changed=expected");
    let dest=std::path::PathBuf::from(std::env::var_os("OUT_DIR").unwrap());
    std::fs::copy("expected",dest.join("value")).unwrap();
}
"#,
    )
    .unwrap();
    let lib = base.join("src/lib.rs");
    fs::write(
        &lib,
        format!(
            "{}\n{}",
            fs::read_to_string(&lib).unwrap(),
            r#"
#[test] fn check_generated() {
    let expected=std::fs::read_to_string("expected").unwrap();
    assert_eq!(include_str!(concat!(env!("OUT_DIR"),"/value")), expected);
    assert_eq!(child::read(),expected.parse::<usize>().unwrap());
}
"#
        ),
    )
    .unwrap();
    git(base, &["add", "."]);
    git(
        base,
        &[
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.org",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "generated inputs",
        ],
    );
    f.checkout();
    for (i, t) in f.trees.iter().enumerate().skip(1) {
        fs::write(
            t.join("child/src/lib.rs"),
            format!("pub fn read()->usize{{{i}}}"),
        )
        .unwrap();
    }
    success(f.build(0, true).output().unwrap());
    for output in f.wave(true).1 {
        assert!(
            output.matches("skyforge: candidate").count() >= 2,
            "{output}"
        );
    }
    // Return to the baseline with a new source edit and verify against disk.
    Fixture::edit(base, 1234);
    fs::write(base.join("child/src/lib.rs"), "pub fn read()->usize{1234}").unwrap();
    success(f.build(0, true).output().unwrap());
}

#[test]
#[ignore]
fn warm_edits() {
    let f = Fixture::new(48, 3);
    f.checkout();
    let start = Instant::now();
    success(f.build(0, true).output().unwrap());
    println!("baseline {:?}", start.elapsed());
    for edit in 0..=3 {
        for (i, t) in f.trees.iter().enumerate().skip(1) {
            Fixture::edit(t, edit * 100 + i);
        }
        for shared in [false, true] {
            let (elapsed, out) = f.wave(shared);
            assert!(out.iter().all(|o| o.contains("49 passed")));
            println!("edit={edit} shared={shared} elapsed={elapsed:?}");
        }
    }
}

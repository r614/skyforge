//! Exercise real Git checkouts and Cargo binaries. No mocked compiler.
#[path = "../src/fixture.rs"]
mod fixture;
use fixture::{checked, Fixture};
use std::{
    fs,
    process::{Command, Output, Stdio},
    time::{Duration, Instant},
};

fn success(out: Output) -> String {
    checked(out).unwrap()
}

impl Fixture {
    fn new(modules: usize, agents: usize) -> Self {
        Self::create(env!("CARGO_BIN_EXE_cargo-skyforge").into(), modules, agents).unwrap()
    }
    fn cmd(&self, i: usize) -> Command {
        self.command(i, true).unwrap()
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

#[test]
fn dependency_mapping_is_explicit_and_keeps_cargo_flags_and_outputs_separate() {
    let f = Fixture::new(2, 1);
    let tree = &f.trees[0];
    fs::write(
        tree.join("build.rs"),
        "include!(concat!(env!(\"CARGO_MANIFEST_DIR\"), \"/src/where.rs\"));\n",
    )
    .unwrap();
    fs::write(
        tree.join("src/where.rs"),
        r#"#[cfg(not(project_option))] compile_error!("lost the project flag");
fn main() {
    println!("cargo:rustc-env=BUILT_FROM={}", file!());
    println!("cargo:rustc-env=ORIGINAL_MANIFEST={}", env!("CARGO_MANIFEST_DIR"));
}"#,
    )
    .unwrap();
    let lib = tree.join("src/lib.rs");
    let mut source = fs::read_to_string(&lib).unwrap();
    source.push_str(
        r#"
#[test] fn build_path() {
    assert_eq!(env!("CARGO_MANIFEST_DIR"), env!("ORIGINAL_MANIFEST"));
    let root = std::env::var("EXPECTED_ROOT").unwrap();
    let expected = std::path::Path::new(&root).join("src/where.rs");
    assert_eq!(std::path::Path::new(env!("BUILT_FROM")), expected);
}
"#,
    );
    fs::write(lib, source).unwrap();
    let original = tree.to_str().unwrap();
    for (mode, expected) in [
        (false, original),
        (true, "/skyforge/src"),
        (false, original),
        (true, "/custom"),
    ] {
        let mut cmd = f.cmd(0);
        cmd.arg("share");
        if mode {
            cmd.arg("--remap-dependencies");
        }
        let mut flags = String::from("--cfg=project_option");
        if expected == "/custom" {
            flags.push_str(&format!("\x1f--remap-path-prefix={original}=/custom"));
        }
        success(
            cmd.args(["test", "--release", "--offline", "--lib"])
                .env("EXPECTED_ROOT", expected)
                .env("__CARGO_TEST_FORCE_ARGFILE", "1")
                .env("CARGO_ENCODED_RUSTFLAGS", flags)
                .output()
                .unwrap(),
        );
    }
    assert!(f.stats().contains("histories=2 "));
}

#[test]
fn matching_project_remaps_preserve_paths_and_unrelated_remaps_stay_private() {
    let f = Fixture::new(2, 1);
    f.checkout().unwrap();
    let mut roots = f.trees.clone();
    roots.sort();
    let flags = roots
        .iter()
        .map(|root| format!("--remap-path-prefix={}=/skyforge/src", root.display()))
        .collect::<Vec<_>>()
        .join("\x1f");
    for (i, tree) in f.trees.iter().enumerate() {
        let lib = tree.join("src/lib.rs");
        let mut source = fs::read_to_string(&lib).unwrap();
        source.push_str("\ninclude!(concat!(env!(\"CARGO_MANIFEST_DIR\"),\"/src/here.rs\"));\n");
        fs::write(lib, source).unwrap();
        fs::write(
            tree.join("src/here.rs"),
            r#"#[test] fn included() {
                let path = std::path::Path::new(env!("EXPECTED_ROOT")).join("src/here.rs");
                assert_eq!(std::path::Path::new(file!()), path);
            }"#,
        )
        .unwrap();
        let out = success(
            f.build(i, true)
                .env("CARGO_ENCODED_RUSTFLAGS", &flags)
                .env("EXPECTED_ROOT", "/skyforge/src")
                .env("__CARGO_TEST_FORCE_ARGFILE", "1")
                .output()
                .unwrap(),
        );
        assert!(
            out.contains(if i == 0 {
                "skyforge: cold"
            } else {
                "skyforge: candidate"
            }),
            "{out}"
        );
    }
    let other = format!("--remap-path-prefix={}=/custom", f.trees[1].display());
    let out = success(
        f.build(1, true)
            .env("CARGO_ENCODED_RUSTFLAGS", other)
            .env("EXPECTED_ROOT", "/custom")
            .output()
            .unwrap(),
    );
    assert!(
        !out.contains("skyforge: cold") && !out.contains("skyforge: candidate"),
        "{out}"
    );
    assert!(f.stats().contains("histories=1 "));
}

#[test]
fn incremental_history_across_new_worktrees() {
    let f = Fixture::new(2, 2);
    // Exercise Cargo's oversized-command fallback on every platform. A
    // normal command in the sibling must see the response-file producer.
    let base = success(
        f.build(0, true)
            .env("__CARGO_TEST_FORCE_ARGFILE", "1")
            .output()
            .unwrap(),
    );
    assert!(base.contains("skyforge: cold"), "{base}");
    f.checkout().unwrap();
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
    Fixture::edit(t, 876).unwrap();
    let fixed = success(
        f.build(2, true)
            .env("__CARGO_TEST_FORCE_ARGFILE", "1")
            .output()
            .unwrap(),
    );
    assert!(fixed.contains("skyforge: candidate"), "{fixed}");
    // Independent cold builds must agree on each tree's own runtime oracle.
    f.wave(false);
}
#[test]
fn cold_fanout() {
    let f = Fixture::new(2, 3);
    f.checkout().unwrap();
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
    f.checkout().unwrap();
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
            "{}\n[dependencies]\nchild={{path='child'}}\nlocal_macro={{path='local_macro'}}\n",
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
    fs::create_dir_all(base.join("local_macro/src")).unwrap();
    fs::write(
        base.join("local_macro/Cargo.toml"),
        "[package]\nname='local_macro'\nversion='0.1.0'\nedition='2021'\n[lib]\nproc-macro=true\n",
    )
    .unwrap();
    fs::write(
        base.join("local_macro/src/lib.rs"),
        r#"
use proc_macro::TokenStream;
#[proc_macro]
pub fn value(_:TokenStream)->TokenStream { "0".parse().unwrap() }
"#,
    )
    .unwrap();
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
    assert!(std::path::Path::new(file!()).ends_with("src/lib.rs"));
    assert_eq!(include_bytes!(concat!(env!("OUT_DIR"),"/value")), expected.as_bytes());
    assert_eq!(include!(concat!(env!("OUT_DIR"),"/value")), expected.parse::<usize>().unwrap());
    assert_eq!(local_macro::value!(),expected.parse::<usize>().unwrap());
    assert_eq!(include_str!(concat!(env!("OUT_DIR"),"/value")), expected);
    assert_eq!(child::read(),expected.parse::<usize>().unwrap());
}
"#
        ),
    )
    .unwrap();
    fixture::git(base, &["add", "."]).unwrap();
    fixture::git(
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
    )
    .unwrap();
    f.checkout().unwrap();
    for (i, t) in f.trees.iter().enumerate().skip(1) {
        let mac = t.join("local_macro/src/lib.rs");
        fs::write(
            &mac,
            fs::read_to_string(&mac)
                .unwrap()
                .replace("\"0\"", &format!("\"{i}\"")),
        )
        .unwrap();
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
    Fixture::edit(base, 1234).unwrap();
    let mac = base.join("local_macro/src/lib.rs");
    fs::write(
        &mac,
        fs::read_to_string(&mac)
            .unwrap()
            .replace("\"0\"", "\"1234\""),
    )
    .unwrap();
    fs::write(base.join("child/src/lib.rs"), "pub fn read()->usize{1234}").unwrap();
    success(f.build(0, true).output().unwrap());
}

#[test]
#[ignore]
fn warm_edits() {
    let f = Fixture::new(48, 3);
    f.checkout().unwrap();
    let start = Instant::now();
    success(f.build(0, true).output().unwrap());
    println!("baseline {:?}", start.elapsed());
    for edit in 0..=3 {
        for (i, t) in f.trees.iter().enumerate().skip(1) {
            Fixture::edit(t, edit * 100 + i).unwrap();
        }
        for shared in [false, true] {
            let (elapsed, out) = f.wave(shared);
            assert!(out.iter().all(|o| o.contains("49 passed")));
            println!("edit={edit} shared={shared} elapsed={elapsed:?}");
        }
    }
}

#[test]
fn survives_parallel_edits_without_mutating_baseline() {
    fn contents(root: &std::path::Path) -> std::collections::BTreeMap<std::path::PathBuf, Vec<u8>> {
        let mut files = std::collections::BTreeMap::new();
        for entry in fs::read_dir(root).unwrap() {
            let path = entry.unwrap().path();
            if path.is_dir() {
                files.extend(contents(&path));
            } else {
                files.insert(path.clone(), fs::read(path).unwrap());
            }
        }
        files
    }
    let f = Fixture::new(8, 2);
    f.checkout().unwrap();
    let base = &f.trees[0];
    fs::write(base.join("src/input.rs"), "compile_error!(\"broken\");").unwrap();
    assert!(!f.build(0, true).output().unwrap().status.success());
    assert!(f.stats().contains("sessions=0 "));
    Fixture::edit(base, 0).unwrap();
    success(f.build(0, true).output().unwrap());
    let unit = fs::read_dir(base.join(".git/skyforge/v3"))
        .unwrap()
        .flatten()
        .find(|e| e.file_name().to_string_lossy().starts_with("unit-"))
        .unwrap()
        .path();
    let baseline = fs::read_dir(unit).unwrap().next().unwrap().unwrap().path();
    let original = contents(&baseline);
    assert!(original.keys().any(|p| p.ends_with("dep-graph.bin")));
    for round in 0..3 {
        for (i, tree) in f.trees.iter().enumerate().skip(1) {
            Fixture::edit(tree, 100 * round + i).unwrap();
        }
        for output in f.wave(true).1 {
            assert!(
                output.contains(if round == 0 {
                    "source=baseline"
                } else {
                    "source=private"
                }),
                "{output}"
            );
            assert!(output.contains("9 passed"));
        }
        assert_eq!(contents(&baseline), original);
    }
}

#[test]
fn plain_copies_use_a_stable_group_without_git() {
    let f = Fixture::new(2, 2);
    let trees = &f.trees[1..];
    let home = f.trees[0].join("cargo-home");
    for (i, t) in trees.iter().enumerate() {
        fs::create_dir_all(t.join("src")).unwrap();
        for file in ["Cargo.toml", "src/lib.rs", "src/m0.rs", "src/m1.rs"] {
            fs::copy(f.trees[0].join(file), t.join(file)).unwrap();
        }
        Fixture::edit(t, i + 10).unwrap();
        let out = success(
            f.build(i + 1, true)
                .env("CARGO_HOME", &home)
                .env_remove("SKYFORGE_WORKTREES")
                .env(
                    "SKYFORGE_COPIES",
                    if i == 0 {
                        std::env::join_paths(trees).unwrap()
                    } else {
                        std::env::join_paths(trees.iter().rev()).unwrap()
                    },
                )
                .output()
                .unwrap(),
        );
        assert!(
            out.contains(if i == 0 {
                "source=producer"
            } else {
                "source=baseline"
            }),
            "{out}"
        );
        assert!(out.contains("3 passed"));
    }
    let bad = f
        .build(0, true)
        .env("SKYFORGE_COPIES", std::env::join_paths(trees).unwrap())
        .output()
        .unwrap();
    assert!(!bad.status.success());
    assert!(String::from_utf8_lossy(&bad.stderr).contains("outside SKYFORGE_COPIES"));
}

#[test]
fn adding_an_unreserved_checkout_keeps_existing_flags() {
    let f = Fixture::new(1, 1);
    let build = |i| {
        success(
            f.build(i, true)
                .env_remove("SKYFORGE_WORKTREES")
                .output()
                .unwrap(),
        )
    };
    assert!(build(0).contains("source=producer"));
    f.checkout().unwrap();
    Fixture::edit(&f.trees[0], 42).unwrap();
    // A new mapping would force a new cold producer here.
    assert!(build(0).contains("source=baseline"));
    assert!(build(1).contains("source=producer"));
}

// Run with SKYFORGE_TEST_PREPARED set to the prepared cargo-skyforge
// executable (not the direct launcher) and the matching toolchain.
#[test]
fn prepared_driver_reuses_objects_in_a_late_checkout() {
    let Some(bin) = std::env::var_os("SKYFORGE_TEST_PREPARED") else {
        return;
    };
    let f = Fixture::create(bin.into(), 16, 1).unwrap();
    let build = |i| {
        let output = success(
            f.build(i, true)
                .env_remove("SKYFORGE_WORKTREES")
                .output()
                .unwrap(),
        );
        assert!(
            output.contains("using prepared partition driver"),
            "{output}"
        );
        assert!(output.contains("18 passed"), "{output}");
        output
    };
    let add_include = |i: usize| {
        let src = f.trees[i].join("src");
        let mut lib = fs::read_to_string(src.join("lib.rs")).unwrap();
        lib.push_str(r#"include!(concat!(env!("CARGO_MANIFEST_DIR"),"/src/path.rs"));"#);
        fs::write(src.join("lib.rs"), lib).unwrap();
        fs::write(src.join("path.rs"),r#"#[test] fn included() {
            assert_eq!(std::path::Path::new(file!()),std::path::Path::new("/skyforge/src/src/path.rs"));
        }"#).unwrap();
    };
    add_include(0);
    assert!(build(0).contains("source=producer"));
    let links = |stats: &str| {
        stats
            .split_whitespace()
            .find_map(|s| s.strip_prefix("baseline_links=")?.parse::<usize>().ok())
            .unwrap()
    };
    let before = links(&f.stats());
    f.checkout().unwrap();
    add_include(1);
    assert!(build(1).contains("source=baseline"));
    let stats = f.stats();
    assert!(links(&stats) > before, "{stats}");
    println!(
        "new final-session object links={} {stats}",
        links(&stats) - before
    );
    Fixture::edit(&f.trees[0], 42).unwrap();
    assert!(build(0).contains("source=private"));
}

#[test]
fn cached_mapping_is_used_only_for_verified_checkout_roots() {
    let f = Fixture::new(1, 1);
    f.checkout().unwrap();
    for i in 0..=1 {
        for edit in 0..=1 {
            Fixture::edit(&f.trees[i], 100 + 2 * i + edit).unwrap();
            let mut build = f.build(i, true);
            for (key, _) in std::env::vars_os() {
                if key.to_string_lossy().starts_with("GIT_") {
                    build.env_remove(key);
                }
            }
            let out = success(build.output().unwrap());
            assert_eq!(
                out.contains("skyforge: cached Git mapping"),
                edit == 1,
                "{out}"
            );
        }
    }
    let out = success(f.build(1, true).env("GIT_TRACE", "0").output().unwrap());
    assert!(!out.contains("skyforge: cached Git mapping"), "{out}");
}

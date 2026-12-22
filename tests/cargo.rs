use std::{
    env, fs,
    net::TcpListener,
    path::PathBuf,
    process::{Command, Stdio},
    thread,
    time::{Duration, Instant},
};

const BIN: &str = env!("CARGO_BIN_EXE_cargo-skyforge");
fn port() -> String {
    TcpListener::bind(("127.0.0.1", 0))
        .unwrap()
        .local_addr()
        .unwrap()
        .port()
        .to_string()
}
fn sky(port: &str) -> Command {
    launcher(BIN, port)
}

fn launcher(binary: &str, port: &str) -> Command {
    let mut c = Command::new(binary);
    c.env_remove("RUSTC_WRAPPER")
        .env_remove("SKYFORGE_INNER_WRAPPER")
        .env_remove("RUSTC_WORKSPACE_WRAPPER")
        .env_remove("SKYFORGE_IN_COMPILER")
        .env_remove("SKYFORGE_SHARE")
        .env_remove("SKYFORGE_INTERNAL_STORE")
        .env_remove("SKYFORGE_INTERNAL_ROOTS")
        .env_remove("SKYFORGE_INTERNAL_SOURCE")
        .env_remove("CARGO_BUILD_BUILD_DIR")
        .env_remove("CARGO_TARGET_DIR")
        .env_remove("CARGO_BUILD_TARGET_DIR")
        .env("SKYFORGE_PORT", port)
        .env("SKYFORGE_JOBS", "2")
        .env("SKYFORGE_LINK_JOBS", "1")
        .env("SKYFORGE_IDLE_SECS", "3");
    c
}
fn status(port: &str) -> String {
    let out = sky(port).args(["skyforge", "status"]).output().unwrap();
    assert!(out.status.success(), "{:?}", out.stderr);
    String::from_utf8(out.stdout).unwrap()
}
struct Sandbox(PathBuf);
impl Drop for Sandbox {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

#[test]
fn session_shutdown_only_signals_live_private_sessions() {
    let port = port();
    let sandbox =
        Sandbox(env::temp_dir().join(format!("skyforge-shutdown-{}-{port}", std::process::id())));
    fs::create_dir(&sandbox.0).unwrap();
    let invoke = |extra: &[&str]| {
        sky(&port)
            .env("HOME", &sandbox.0)
            .env("LOCALAPPDATA", &sandbox.0)
            .args(["skyforge", "session", "shutdown"])
            .args(extra)
            .output()
            .unwrap()
    };
    assert!(!invoke(&["unexpected"]).status.success());
    let empty = invoke(&[]);
    assert!(empty.status.success(), "{:?}", empty.stderr);
    let state = sandbox.0.join(".skyforge/sessions-v2");
    let dead = state.join("1111111111111111-2222222222222222");
    let foreign = state.join("other");
    for dir in [&dead, &foreign] {
        fs::create_dir(dir).unwrap();
        fs::write(dir.join("idle"), b"untouched").unwrap();
    }
    fs::write(foreign.join("alive"), b"12").unwrap();
    fs::write(state.join("links-00.sfl"), b"link history").unwrap();
    #[cfg(unix)]
    std::os::unix::fs::symlink(&foreign, state.join("aaaaaaaaaaaaaaaa-bbbbbbbbbbbbbbbb")).unwrap();
    let again = invoke(&[]);
    assert_eq!(again.status.code(), Some(0));
    assert_eq!(again.stdout, empty.stdout);
    assert!(String::from_utf8(again.stdout)
        .unwrap()
        .contains("closed 0 idle sessions, skipped 0"));
    for dir in [dead, foreign] {
        assert!(!dir.join("shutdown").exists());
        assert_eq!(fs::read(dir.join("idle")).unwrap(), b"untouched");
    }
    assert_eq!(
        fs::read(state.join("links-00.sfl")).unwrap(),
        b"link history"
    );
}

#[test]
fn session_reset_preserves_user_outputs_and_unknown_records() {
    let port = port();
    let sandbox =
        Sandbox(env::temp_dir().join(format!("skyforge-reset-{}-{port}", std::process::id())));
    fs::create_dir(&sandbox.0).unwrap();
    let invoke = |args: &[&str]| {
        let bin = if args.first() == Some(&"skyforge") {
            BIN
        } else {
            env!("CARGO_BIN_EXE_skyforge")
        };
        launcher(bin, &port)
            .env("HOME", &sandbox.0)
            .env("LOCALAPPDATA", &sandbox.0)
            .args(args)
            .output()
            .unwrap()
    };
    assert!(invoke(&["session", "shutdown"]).status.success());
    let state = sandbox.0.join(".skyforge/sessions-v2");
    let data = [b"SFLINK05".as_slice(), &[0; 56 + 65 + 32]].concat();
    let left = state.join("links-00.sfl");
    let right = state.join("links-7f.sfl");
    let unrelated = sandbox.0.join("image");
    for path in [&left, &right, &unrelated] {
        fs::write(path, &data).unwrap();
    }
    fs::hard_link(&unrelated, state.join("links-0c.sfl")).unwrap();
    let other = [b"SFLINK06".as_slice(), &data[8..]].concat();
    for (name, contents) in [
        ("links-80.sfl", data.as_slice()),
        ("links-41.sfl", &other),
        ("links-0a.sfl", b"SFLINK05short"),
        ("links-00.sfl.tmp", &data),
    ] {
        fs::write(state.join(name), contents).unwrap();
    }
    fs::create_dir(state.join("links-01.sfl")).unwrap();
    let reset = ["skyforge", "session", "reset"];
    assert!(!invoke(&["session", "reset", "extra"]).status.success());
    assert!(invoke(&["session", "shutdown"]).status.success());
    #[cfg(windows)]
    {
        use std::os::windows::fs::OpenOptionsExt;
        let _locked = fs::File::options()
            .read(true)
            .share_mode(0)
            .open(&right)
            .unwrap();
        assert!(!invoke(&reset).status.success());
    }
    for path in [&left, &right] {
        assert_eq!(fs::read(path).unwrap(), data);
    }
    let result = invoke(&reset);
    assert!(result.status.success(), "{:?}", result.stderr);
    #[cfg(windows)]
    assert!(String::from_utf8(result.stdout)
        .unwrap()
        .contains("reset 2 saved link records"));
    let again = invoke(&["session", "reset"]);
    assert!(again.status.success());
    #[cfg(windows)]
    assert!(String::from_utf8(again.stdout)
        .unwrap()
        .contains("reset 0 saved link records"));
    for path in [left, right] {
        assert_eq!(
            fs::read(path).unwrap(),
            if cfg!(windows) { &data[..8] } else { &data[..] }
        );
    }
    assert_eq!(fs::read(unrelated).unwrap(), data);
    assert_eq!(fs::read(state.join("links-0c.sfl")).unwrap(), data);
    assert_eq!(fs::read(state.join("links-80.sfl")).unwrap(), data);
    assert_eq!(fs::read(state.join("links-41.sfl")).unwrap(), other);
    assert_eq!(
        fs::read(state.join("links-0a.sfl")).unwrap(),
        b"SFLINK05short"
    );
    assert_eq!(fs::read(state.join("links-00.sfl.tmp")).unwrap(), data);
    assert!(state.join("links-01.sfl").is_dir());
}

#[test]
fn project_job_limit_and_custom_wrapper_match_cargo() {
    let port = port();
    let sandbox =
        Sandbox(env::temp_dir().join(format!("skyforge-config-{}-{port}", std::process::id())));
    let dir = &sandbox.0;
    fs::create_dir_all(dir.join(".cargo")).unwrap();
    fs::write(dir.join("Cargo.toml"), "[package]\nname='fixture'\nversion='1.0.0'\nedition='2021'\n[lib]\npath='lib.rs'\n[workspace]\n").unwrap();
    fs::write(dir.join("lib.rs"), "pub fn f() {}").unwrap();
    fs::write(
        dir.join("build.rs"),
        r#"fn main(){ assert_eq!(std::env::var("NUM_JOBS").unwrap(), "1"); }"#,
    )
    .unwrap();
    let config = dir.join(".cargo/config.toml");
    fs::write(&config, "[build]\njobs=1\n").unwrap();
    let run = |args: &[&str]| {
        sky(&port)
            .current_dir(dir)
            .env_remove("CARGO_BUILD_JOBS")
            .env_remove("CARGO_BUILD_RUSTC_WRAPPER")
            .arg("skyforge")
            .args(args)
            .output()
            .unwrap()
    };
    for expected in [
        "completed compiler wrappers=",
        "completed compiler wrappers=0,",
    ] {
        let out = run(&["explain", "check", "--offline"]);
        let log = String::from_utf8_lossy(&out.stderr);
        assert!(
            out.status.success() && log.contains(expected) && log.contains("object reuse unknown"),
            "{log}"
        );
    }
    fs::write(
        &config,
        "[build]\nrustc-wrapper='skyforge-missing-configured-wrapper'\n",
    )
    .unwrap();
    let out = run(&["check", "--offline"]);
    assert!(!out.status.success());
    assert!(String::from_utf8_lossy(&out.stderr).contains("skyforge-missing-configured-wrapper"));
}

#[test]
fn concurrent_cargo_builds_have_independent_outputs_and_shutdown() {
    let port = port();
    assert!(status(&port).contains("stopped"));
    let sandbox =
        Sandbox(env::temp_dir().join(format!("skyforge test {} {port}", std::process::id())));
    let mut builds = vec![];
    for i in 0..3 {
        let dir = sandbox.0.join(i.to_string());
        fs::create_dir_all(dir.join("src")).unwrap();
        fs::write(
            dir.join("Cargo.toml"),
            "[package]\nname='same'\nversion='0.0.1'\nedition='2021'\n[workspace]\n",
        )
        .unwrap();
        fs::write(
            dir.join("src/lib.rs"),
            format!("pub fn get()->u32{{{i}}}\n#[test] fn local(){{assert_eq!(get(),{i});}}"),
        )
        .unwrap();
        let mut command = if i == 0 {
            launcher(env!("CARGO_BIN_EXE_skyforge"), &port)
        } else {
            let mut command = sky(&port);
            command.arg("skyforge");
            command
        };
        let child = command
            .current_dir(&dir)
            .args([
                "test",
                "--offline",
                "--lib",
                "--release",
                "--",
                "--exact",
                "local",
            ])
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .unwrap();
        builds.push(child);
    }
    for child in builds {
        let out = child.wait_with_output().unwrap();
        assert!(
            out.status.success(),
            "{}",
            String::from_utf8_lossy(&out.stderr)
        );
        eprintln!("{}", String::from_utf8_lossy(&out.stderr));
        assert!(String::from_utf8_lossy(&out.stdout).contains("1 passed"));
    }
    let stats = status(&port);
    assert!(
        stats.contains("peak=1 ") && stats.contains("grants=3 "),
        "{stats}"
    );
    let dir = sandbox.0.join("0");
    fs::write(
        dir.join("src/lib.rs"),
        "pub fn bad() { let _: i32 = false; }",
    )
    .unwrap();
    let failed = sky(&port)
        .current_dir(&dir)
        .args(["skyforge", "check", "--offline"])
        .output()
        .unwrap();
    assert_eq!(failed.status.code(), Some(101));
    assert!(String::from_utf8_lossy(&failed.stderr).contains("E0308"));
    let start = Instant::now();
    while !status(&port).contains("stopped") {
        assert!(
            start.elapsed() < Duration::from_secs(10),
            "broker never stopped"
        );
        thread::sleep(Duration::from_millis(200));
    }
}

#[test]
fn invalid_limit_does_not_spawn_service() {
    let p = port();
    let out = sky(&p)
        .env("SKYFORGE_JOBS", "0")
        .args(["rustc", "--crate-name", "x", "--out-dir", "."])
        .output()
        .unwrap();
    assert!(!out.status.success());
    assert!(String::from_utf8_lossy(&out.stderr).contains("SKYFORGE_JOBS"));
    assert!(status(&p).contains("stopped"));
}

#[cfg(unix)]
#[test]
fn cancelled_waiters_release_their_places() {
    let p = port();
    let spawn = |script: &str| {
        sky(&p)
            .env("SKYFORGE_JOBS", "1")
            .stdin(Stdio::piped())
            .args([
                "sh",
                "-c",
                script,
                "--",
                "--crate-name",
                "x",
                "--out-dir",
                ".",
            ])
            .spawn()
            .unwrap()
    };
    let until = |text: &str| {
        let start = Instant::now();
        loop {
            let observed = status(&p);
            if observed.contains(text) {
                break;
            }
            assert!(
                start.elapsed() < Duration::from_secs(6),
                "waiting for {text}, last status was {observed}"
            );
            thread::sleep(Duration::from_millis(20));
        }
    };
    // Hold the first lease until the cancellation is observed. A fixed
    // sleep can expire before a busy runner starts polling the queue.
    let mut first = spawn("read -r line || exit 0");
    until("active=1");
    let mut second = spawn("exit 5");
    until("queued=1");
    second.kill().unwrap();
    second.wait().unwrap();
    until("queued=0");
    let mut third = spawn("exit 17");
    until("queued=1");
    drop(first.stdin.take());
    assert!(first.wait().unwrap().success());
    assert_eq!(third.wait().unwrap().code(), Some(17));
    until("active=0");
    assert!(status(&p).contains("grants=2 "));
}

#[cfg(unix)]
#[test]
fn cache_key_orders_only_matching_dependencies() {
    use std::os::unix::fs::PermissionsExt;
    let p = port();
    let dir = Sandbox(env::temp_dir().join(format!("skyforge cache {} {p}", std::process::id())));
    fs::create_dir(&dir.0).unwrap();
    let cache = dir.0.join("sccache");
    // A stand-in wrapper reports overlapping misses by exiting with code 9.
    fs::write(
        &cache,
        r#"#!/bin/sh
test "$1" = "rustc" || exit 8
mkdir "$3" || exit 9
sleep 1
rmdir "$3"
"#,
    )
    .unwrap();
    fs::set_permissions(&cache, fs::Permissions::from_mode(0o755)).unwrap();
    let mut children = vec![];
    for name in ["dep", "dep", "other"] {
        children.push(
            sky(&p)
                .current_dir(&dir.0)
                .env_remove("CARGO_PRIMARY_PACKAGE")
                .env("SKYFORGE_INNER_WRAPPER", &cache)
                .args([
                    "rustc",
                    "--crate-name",
                    name,
                    "--out-dir",
                    ".",
                    "--crate-type",
                    "lib",
                ])
                .spawn()
                .unwrap(),
        );
    }
    for mut child in children {
        assert!(child.wait().unwrap().success());
    }
    let stats = status(&p);
    assert!(
        stats.contains("peak=2 ") && stats.contains("grants=3 "),
        "{stats}"
    );
}

#[test]
fn compiler_probes_bypass_the_queue() {
    let p = port();
    let out = sky(&p).args(["rustc", "-vV"]).output().unwrap();
    assert!(out.status.success());
    assert!(String::from_utf8_lossy(&out.stdout).contains("rustc "));
    assert!(status(&p).contains("stopped"));
}

#[test]
fn plain_cargo_can_opt_in_through_the_environment() {
    let p = port();
    let dir = Sandbox(env::temp_dir().join(format!("skyforge direct {} {p}", std::process::id())));
    fs::create_dir_all(dir.0.join("src")).unwrap();
    fs::write(
        dir.0.join("Cargo.toml"),
        "[package]\nname='direct'\nversion='0.0.1'\nedition='2021'\n[workspace]\n",
    )
    .unwrap();
    fs::write(dir.0.join("src/lib.rs"), "pub fn get() -> i32 {42}").unwrap();
    let out = Command::new(env::var_os("CARGO").unwrap_or_else(|| "cargo".into()))
        .current_dir(&dir.0)
        .env("SKYFORGE_PORT", &p)
        .env("RUSTC_WRAPPER", BIN)
        .env("SKYFORGE_IDLE_SECS", "3")
        .env_remove("CARGO_TARGET_DIR")
        .env_remove("CARGO_BUILD_TARGET_DIR")
        .env_remove("RUSTC_WORKSPACE_WRAPPER")
        .env_remove("SKYFORGE_INNER_WRAPPER")
        .env_remove("SKYFORGE_IN_COMPILER")
        .env_remove("SKYFORGE_SHARE")
        .env_remove("SKYFORGE_INTERNAL_STORE")
        .env_remove("SKYFORGE_INTERNAL_ROOTS")
        .env_remove("SKYFORGE_INTERNAL_SOURCE")
        .env_remove("CARGO_BUILD_BUILD_DIR")
        .env_remove("SKYFORGE_JOBS")
        .args(["check", "--offline"])
        .output()
        .unwrap();
    assert!(
        out.status.success(),
        "{}",
        String::from_utf8_lossy(&out.stderr)
    );
    let stats = status(&p);
    assert!(
        stats.contains("grants=1 "),
        "{stats} {}",
        String::from_utf8_lossy(&out.stderr)
    );
}

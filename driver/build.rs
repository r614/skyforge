//! Build the optional driver only against compiler revisions we have tested.
//! This probe runs at accelerator build time, never in a project's build.
use std::{env, process::Command};

const SUPPORTED: &[(&str, &str)] = &[
    ("1.100.1", "20ddd01716a87c0fcf06ae4752d85a4abc15bcdf"),
    (
        "1.101.0-nightly",
        "d080e7dff1b0fc54541545252818f8cccf995d05",
    ),
];

fn main() {
    println!("cargo:rustc-check-cfg=cfg(skyforge_partition)");
    println!("cargo:rustc-check-cfg=cfg(skyforge_shared)");
    println!("cargo:rerun-if-changed=build.rs");
    let output = Command::new(env::var_os("RUSTC").unwrap())
        .arg("-vV")
        .output()
        .expect("probe driver compiler");
    assert!(output.status.success(), "rustc -vV failed");
    let info = String::from_utf8(output.stdout).unwrap();
    let field = |prefix: &str| {
        info.lines()
            .find_map(|line| line.strip_prefix(prefix))
            .unwrap_or_else(|| panic!("missing {prefix} in rustc -vV"))
    };
    let revision = field("commit-hash: ");
    let release = field("release: ");
    assert!(
        SUPPORTED.contains(&(release, revision)),
        "unsupported Skyforge driver compiler {release} ({revision})"
    );
    let host = env::var("HOST").unwrap();
    assert_eq!(host, field("host: "), "compiler host mismatch");
    assert_eq!(
        host,
        env::var("TARGET").unwrap(),
        "build the driver for its host"
    );
    println!("cargo:rustc-env=SKYFORGE_COMPILER_ID={revision}-{host}");
    if host == "x86_64-pc-windows-msvc" {
        let manifest = env::current_dir().unwrap().join("windows.manifest.xml");
        println!("cargo:rerun-if-changed=windows.manifest.xml");
        println!("cargo:rustc-link-arg-bin=skyforge-rustc=/MANIFEST:EMBED");
        println!(
            "cargo:rustc-link-arg-bin=skyforge-rustc=/MANIFESTINPUT:{}",
            manifest.to_str().unwrap()
        );
    }
}

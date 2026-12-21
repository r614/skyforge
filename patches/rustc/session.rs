//! Experimental launcher only. The normal Skyforge entry point is unchanged.
#![feature(windows_by_handle)]
use std::env;

mod receipt;

// Only this experimental launcher understands the development preset.
// Resolve it before starting Cargo, without changing the invoking shell,
// Cargo's arguments or the project's files.
fn development() -> Result<(), &'static str> {
    let Some(mode) = env::var_os("SKYFORGE_DEVELOPMENT") else {
        return Ok(());
    };
    if !env::args_os().skip(1).take(2).eq(["session", "test"]) {
        return Ok(());
    }
    if !cfg!(skyforge_bitcode) {
        return Err("build the development driver with python tools/build_experiment.py --bitcode");
    }
    let slots = match mode.to_str() {
        Some("retained") => false,
        Some("slots") => true,
        _ => return Err("SKYFORGE_DEVELOPMENT must be retained or slots"),
    };
    for (key, value) in [
        ("SKYFORGE_MSVC_INCREMENTAL", "tests"),
        ("SKYFORGE_GRAPH_WRITES", "checkpoint"),
        ("SKYFORGE_CHECKPOINT_INTERVAL", "6"),
        ("SKYFORGE_METADATA_VIEW", "read"),
        ("SKYFORGE_COMPACT_RESOLVER", "1"),
        ("SKYFORGE_RELEASE_GRAPH", "early"),
        ("SKYFORGE_BORROW_BITCODE", "1"),
        (
            "SKYFORGE_OBJECT_STAGE",
            if slots { "journal" } else { "digest" },
        ),
        ("SKYFORGE_BATCH_CGU", if slots { "slots" } else { "retain" }),
    ] {
        env::set_var(key, value);
    }
    if slots {
        env::set_var("SKYFORGE_CGU_GROUPS", "pool");
        env::remove_var("SKYFORGE_RECYCLE_INPUTS");
    } else {
        env::remove_var("SKYFORGE_CGU_GROUPS");
    }
    if cfg!(skyforge_rotation) {
        for (key, value) in [
            ("SKYFORGE_GRAPH_READ", "read"),
            ("SKYFORGE_QUERY_VIEW", "read"),
            ("SKYFORGE_SYSROOT_VIEW", "read"),
            ("SKYFORGE_STREAM_DRIVER", "1"),
            ("SKYFORGE_BATCH_DRIVER", "1"),
        ] {
            env::set_var(key, value);
        }
        // Only retained names can be rotated. The journal owns
        // a separate namespace with its own lifetime and receipt.
        if !slots {
            env::set_var("SKYFORGE_RECYCLE_INPUTS", "1");
        }
    }
    // Nested Skyforge builds make their own choice.
    env::remove_var("SKYFORGE_DEVELOPMENT");
    eprintln!(
        "skyforge: development links ({}) disable MSVC dead-code removal and identical-code folding",
        mode.to_string_lossy()
    );
    Ok(())
}

fn main() -> std::process::ExitCode {
    // Detached requests need the same environment in every client and
    // the host. The host creates one checkpoint tag for its lifetime.
    if cfg!(skyforge_bitcode)
        && env::args_os().nth(1).is_some_and(|arg| arg == "test" || arg == "--skyforge-host")
    {
        return cargo_skyforge::main();
    }
    if let Err(message) = development() {
        eprintln!("skyforge: {message}");
        return std::process::ExitCode::FAILURE;
    }
    if env::var("SKYFORGE_GRAPH_WRITES").as_deref() == Ok("checkpoint") {
        // This tag controls only how often a complete checkpoint is
        // saved. Resuming must still match rustc's actual last finalized
        // directory and period. Never resume a linker's private journal.
        let resume = env::var("SKYFORGE_RESUME_CHECKPOINT").as_deref() == Ok("1")
            && env::var("SKYFORGE_OBJECT_STAGE").as_deref() == Ok("digest")
            && env::var("SKYFORGE_BATCH_CGU").as_deref() == Ok("retain");
        let tag = if resume {
            u64::from_le_bytes(*b"resume01")
        } else {
            receipt::nonce()
        };
        env::set_var("SKYFORGE_CHECKPOINT_SESSION", format!("{tag:016x}"));
    }
    let _owner = if env::var("SKYFORGE_OBJECT_STAGE").as_deref() == Ok("journal") {
        env::remove_var(receipt::TOKEN);
        env::remove_var(receipt::SLOTS);
        receipt::create().ok().map(|(file, id)| {
            let slots = if env::var("SKYFORGE_BATCH_CGU").as_deref() == Ok("slots") {
                receipt::create_slots(&id).map(|(owner, slot_id)| {
                    env::set_var(receipt::SLOTS, slot_id);
                    owner
                })
            } else {
                None
            };
            env::set_var(receipt::TOKEN, id);
            (file, slots)
        })
    } else {
        None
    };
    cargo_skyforge::main()
}

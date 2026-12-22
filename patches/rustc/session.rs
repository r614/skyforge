//! Experimental launcher only. The normal Skyforge entry point is unchanged.
#![feature(windows_by_handle)]
use std::env;

mod receipt;

// Only this experimental launcher understands the development preset.
// Resolve it before starting Cargo, without changing the invoking shell,
// Cargo's arguments or the project's files.
fn development(persistent: bool) -> Result<(), &'static str> {
    let Some(mode) = env::var_os("SKYFORGE_DEVELOPMENT") else {
        return Ok(());
    };
    if persistent {
        // Never interpret a test-harness argument as a Cargo profile flag.
        if (mode != "retained" && mode != "slots")
            || !env::args_os()
                .skip(1)
                .take_while(|s| s != "--")
                .any(|s| s == "--release")
            || env::var_os("SKYFORGE_PERSIST").is_some_and(|v| v != "1")
            || env::var_os("SKYFORGE_REPEAT").is_some()
            || env::var_os("SKYFORGE_SYSTEM").is_some()
        {
            return Ok(());
        }
    } else if !env::args_os().skip(1).take(2).eq(["session", "test"]) {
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
    if slots && !persistent {
        env::set_var("SKYFORGE_CGU_GROUPS", "pool");
        env::remove_var("SKYFORGE_RECYCLE_INPUTS");
    } else if persistent {
        // Keep the same placement policy as the compact persistent path.
        for (key, value) in [
            ("SKYFORGE_CGU_GROUPS", "auto"),
            ("SKYFORGE_FUNCTIONS", "auto"),
        ] {
            if env::var_os(key).is_none() {
                env::set_var(key, value);
            }
        }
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

// The actual Cargo parent owns any link receipt, including when both
// persistent slots are busy. No private tokens enter the rendezvous key.
fn reserve(cmd: &mut std::process::Command) -> Option<(std::fs::File, receipt::Owner)> {
    cmd.env_remove(receipt::TOKEN)
        .env_remove(receipt::SLOTS)
        .env_remove("SKYFORGE_RESUME_LINK");
    if env::var("SKYFORGE_OBJECT_STAGE").as_deref() != Ok("journal") {
        return None;
    }
    // Only the detached host has a private, checked rendezvous root.
    // A busy host's one-shot fallback keeps an independent namespace.
    if env::var("SKYFORGE_RESUME_LINK").as_deref() == Ok("1")
        && env::args_os().nth(1).as_deref() == Some("--skyforge-host".as_ref())
    {
        if let Some((file, token, owner, slots)) = receipt::resume() {
            cmd.env(receipt::TOKEN, token)
                .env(receipt::SLOTS, slots)
                .env("SKYFORGE_RESUME_LINK", "1");
            return Some((file, owner));
        }
    }
    let (file, token) = receipt::create().ok()?;
    let (owner, slots) = receipt::create_slots(&token)?;
    cmd.env(receipt::TOKEN, token).env(receipt::SLOTS, slots);
    Some((file, owner))
}

fn main() -> std::process::ExitCode {
    let mut args = env::args_os().skip(1);
    let first = args.next();
    if cfg!(skyforge_bitcode) && first.as_deref() == Some("--skyforge-host".as_ref()) {
        return cargo_skyforge::prepared_main(reserve);
    }
    let persistent = cfg!(skyforge_bitcode)
        && first.is_some_and(|arg| {
            arg == "test" || (arg == "share" && args.next().is_some_and(|s| s == "test"))
        });
    if let Err(message) = development(persistent) {
        eprintln!("skyforge: {message}");
        return std::process::ExitCode::FAILURE;
    }
    if persistent {
        return cargo_skyforge::prepared_main(reserve);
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
        // Interactive sessions own only temporary names. Only reserve()
        // enables a shutdown handoff after winning the repeatable spool.
        env::remove_var("SKYFORGE_RESUME_LINK");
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

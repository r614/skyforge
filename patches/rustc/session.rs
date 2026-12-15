//! Experimental launcher only. The normal Skyforge entry point is unchanged.
#![feature(windows_by_handle)]
use std::env;

mod receipt;

fn main() -> std::process::ExitCode {
    if env::var("SKYFORGE_GRAPH_WRITES").as_deref() == Ok("checkpoint") {
        // Allow a complete save on the first change to each test unit
        // even if a previous launcher left a deferral available.
        env::set_var(
            "SKYFORGE_CHECKPOINT_SESSION",
            format!("{:016x}", receipt::nonce()),
        );
    }
    let _owner = if env::var("SKYFORGE_OBJECT_STAGE").as_deref() == Ok("journal") {
        env::remove_var(receipt::TOKEN);
        receipt::create().ok().map(|(file, id)| {
            env::set_var(receipt::TOKEN, id);
            file
        })
    } else {
        None
    };
    cargo_skyforge::main()
}

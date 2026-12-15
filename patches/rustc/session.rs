//! Experimental launcher only. The normal Skyforge entry point is unchanged.
#![feature(windows_by_handle)]
use std::env;

mod receipt;

fn main() -> std::process::ExitCode {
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

//! The prepared Cargo executor is the only consumer of this protocol.
use rustc_middle::{
    mir::TerminatorKind,
    mono::MonoItem,
    ty::{InstanceKind, TyCtxt},
};
use rustc_span::def_id::LOCAL_CRATE;
use std::{env, process::ExitCode, sync::OnceLock};

static RECORD: OnceLock<()> = OnceLock::new();

// Before any compiler threads start. Restore the actual environment for
// sccache's dep-info pass as well as the real compilation.
pub fn prepare() -> Option<ExitCode> {
    if env::var_os("SKYFORGE_SESSION_DRIVER").as_deref() != Some("1".as_ref()) {
        return None;
    }
    if env::args_os().nth(1).as_deref() == Some("--skyforge-registry-v1".as_ref()) {
        println!("skyforge-registry-v1");
        return Some(ExitCode::SUCCESS);
    }
    // A fixed variable in a project configuration must not turn on a
    // compiler protocol. Only act on a request scoped to this launcher.
    let build = env::var("SKYFORGE_BUILD").ok()?.parse::<u32>().ok()?;
    let request = format!("SKYFORGE_INTERNAL_REGISTRY_V1_{build}");
    let value = env::var_os(&request)?;
    env::remove_var(&request);
    if value == "record" {
        let _ = RECORD.set(());
    } else {
        if !std::path::Path::new(&value).is_absolute()
            || env::var_os("CARGO_SKYFORGE_ENV_V1").as_deref() != Some("1".as_ref())
            || env::var_os("CARGO_RUSTC_CURRENT_DIR").is_some()
        {
            eprintln!("skyforge: conflicting registry compiler environment");
            return Some(ExitCode::FAILURE);
        }
        env::set_var("CARGO_RUSTC_CURRENT_DIR", value);
        env::remove_var("CARGO_SKYFORGE_ENV_V1");
    }
    None
}

// An assembler directive such as .incbin can read a file absent from
// dep-info. Inspect the actual partition already submitted to LLVM, including
// upstream generics. Native libraries can also add untracked archive members.
pub fn attest(tcx: TyCtxt<'_>) {
    if RECORD.get().is_none()
        || !tcx.native_libraries(LOCAL_CRATE).is_empty()
        || tcx.crates(()).iter().any(|&id| {
            // The pinned locator prefers rmeta when producing an rlib, but
            // it can fall back to the archive if metadata is missing. Never
            // assume an in-flight rlib was unused. Ask the actual compiler.
            let source = tcx.used_crate_source(id);
            tcx.crate_dep_kind(id).macros_only()
                || source
                    .rlib
                    .iter()
                    .chain(&source.dylib)
                    .chain(&source.sdylib_interface)
                    .any(|path| !path.starts_with(tcx.sess.opts.sysroot.path()))
        })
    {
        return;
    }
    for unit in tcx.collect_and_partition_mono_items(()).codegen_units {
        for item in unit.items().keys() {
            match item {
                MonoItem::GlobalAsm(_) => return,
                MonoItem::Static(_) => {}
                MonoItem::Fn(instance) => {
                    if !matches!(instance.def, InstanceKind::Item(_) | InstanceKind::Shim(_))
                        || tcx
                            .instance_mir(instance.def)
                            .basic_blocks
                            .iter()
                            .any(|bb| {
                                matches!(bb.terminator().kind, TerminatorKind::InlineAsm { .. })
                            })
                    {
                        return;
                    }
                }
            }
        }
    }
    // A necessary condition only. Cargo also requires successful exit, verified
    // dep-info, a supported command, and no other diagnostics.
    eprintln!("skyforge: registry-v1 checked");
}

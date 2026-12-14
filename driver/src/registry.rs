//! The prepared Cargo executor is the only consumer of this protocol.
use rustc_middle::{
    mir::TerminatorKind,
    mono::MonoItem,
    ty::{InstanceKind, TyCtxt},
};
use rustc_span::def_id::LOCAL_CRATE;
use std::{env, fs, path::PathBuf, process::ExitCode, sync::OnceLock};

static RECORD: OnceLock<()> = OnceLock::new();
static STAGE: OnceLock<(PathBuf, fs::File)> = OnceLock::new();

#[path = "registry_stage.rs"]
mod stage;

fn acquire(path: PathBuf) -> Option<(PathBuf, fs::File)> {
    let package = PathBuf::from(env::var_os("CARGO_MANIFEST_DIR")?);
    let sources = package.parent()?.parent()?;
    let home = sources.parent()?.parent()?;
    let base = home.join("skyforge");
    let store = base.join("cgu-v1");
    let work = path.parent()?;
    let unit = work.parent()?;
    if env::var_os("SKYFORGE_REGISTRY_CGU").as_deref() != Some("1".as_ref())
        || !path.is_absolute()
        || path
            .components()
            .any(|c| c == std::path::Component::ParentDir)
        || sources != home.join("registry/src")
        || unit.parent()? != store
        || !stage::directory(&base)
        || !stage::directory(&store)
        || !stage::unit(unit)
        || !work.ends_with("working")
        || !stage::directory(work)
        || !stage::directory(&work.join("out"))
        || !stage::directory(&work.join("next"))
        || !stage::owner(path.file_name()?)
        || !path
            .symlink_metadata()
            .is_ok_and(|m| m.is_file() && stage::plain(&m))
    {
        return None;
    }
    // A genuine request already has a shared lock held by Cargo. Take a
    // second shared lock so recovery cannot remove the stage if Cargo exits.
    let owner = fs::File::open(&path).ok()?;
    if !matches!(owner.try_lock(), Err(fs::TryLockError::WouldBlock)) {
        return None;
    }
    owner.try_lock_shared().ok()?;
    path.exists().then(|| (work.to_owned(), owner))
}

// Before any compiler threads start. Restore the actual environment for
// sccache's dep-info pass as well as the real compilation.
pub fn prepare() -> Option<ExitCode> {
    if env::var_os("SKYFORGE_SESSION_DRIVER").as_deref() != Some("1".as_ref()) {
        return None;
    }
    let first = env::args_os().nth(1);
    if first.as_deref() == Some("--skyforge-registry-v1".as_ref()) {
        println!("skyforge-registry-v1");
        return Some(ExitCode::SUCCESS);
    }
    if first.as_deref() == Some("--skyforge-cgu-v1".as_ref()) {
        println!("skyforge-cgu-v1");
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
    } else if let Some(path) = value.to_str().and_then(|v| v.strip_prefix("cgu:")) {
        let Some(stage) = acquire(path.into()) else {
            eprintln!("skyforge: invalid registry reservation");
            return Some(ExitCode::FAILURE);
        };
        let _ = STAGE.set(stage);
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

// Keep the real command line, generated source paths and working directory
// visible to procedural macros. Only rustc's own scratch output path changes.
pub fn configure(config: &mut rustc_interface::interface::Config) {
    let Some((stage, _)) = STAGE.get() else {
        return;
    };
    if config.opts.incremental.is_some()
        || config.opts.cg.linker_plugin_lto.enabled()
        || config.output_file.is_some()
        || config.output_dir.is_none()
    {
        rustc_session::EarlyDiagCtxt::new(config.opts.error_format)
            .early_fatal("invalid Skyforge registry compilation");
    }
    // Preserve the existing argv, even on Windows at the response file
    // threshold. Keep the ordinary host release CGU count when unspecified.
    config.opts.incremental = Some(stage.join("next/inc"));
    config.opts.cli_forced_codegen_units.get_or_insert(16);
    config.output_dir = Some(stage.join("out"));
}

// An assembler directive such as .incbin can read a file absent from
// dep-info. Inspect the actual partition already submitted to LLVM, including
// upstream generics. Native libraries can also add untracked archive members.
pub fn attest(tcx: TyCtxt<'_>) {
    if (RECORD.get().is_none() && STAGE.get().is_none())
        || !tcx.native_libraries(LOCAL_CRATE).is_empty()
        || (STAGE.get().is_none()
            && tcx.crates(()).iter().any(|&id| {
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
            }))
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
    if let Some((stage, _)) = STAGE.get() {
        // An incremental seed never replaces expansion, analysis or linking.
        // Name the exact working session so the executor can count file reuse.
        if let Some(prefix) = tcx
            .incr_comp_session
            .and_then(|s| s.new_session_directory.file_name())
            .and_then(|s| s.to_str())
            .and_then(|s| s.strip_suffix("working"))
        {
            use std::io::Write;
            if let Ok(mut f) = fs::File::create_new(stage.join("checked")) {
                let _ = f.write_all(prefix.as_bytes());
            }
        }
        return;
    }
    // A necessary condition only. Cargo also requires successful exit, verified
    // dep-info, a supported command, and no other diagnostics.
    eprintln!("skyforge: registry-v1 checked");
}

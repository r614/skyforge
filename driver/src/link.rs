//! Development-only MSVC incremental links for the pinned compiler.
//! Leave LINK in charge of the .ilk database and full-link fallback. Never
//! share that database, the PDB or the executable across output directories.
#[cfg(all(windows, target_env = "msvc"))]
extern crate object;
#[cfg(all(windows, target_env = "msvc"))]
use rustc_codegen_ssa::{CompiledModule, ModuleKind};
use rustc_codegen_ssa::{CompiledModules, CrateInfo};
use rustc_interface::interface::Config;
#[cfg(all(windows, target_env = "msvc"))]
use rustc_middle::middle::exported_symbols::SymbolExportKind;
use rustc_session::{config::OutputType, Session};
use rustc_structures::CrateType;
use std::{env, path::Path};
#[cfg(all(windows, target_env = "msvc"))]
use std::{fs, time::SystemTime};

const ARGS: [&str; 2] = ["/OPT:NOREF,NOICF", "/INCREMENTAL"];

#[cfg(all(
    target_arch = "x86_64",
    any(
        all(windows, target_env = "msvc"),
        all(skyforge_shared, target_os = "linux", target_env = "gnu")
    )
))]
#[path = "link_runtime.rs"]
pub(crate) mod runtime;

pub fn configure(config: &mut Config, trace: bool, select_lld: bool) -> bool {
    #[cfg(all(
        target_arch = "x86_64",
        any(
            all(windows, target_env = "msvc"),
            all(skyforge_shared, target_os = "linux", target_env = "gnu")
        )
    ))]
    if config.opts.test
        && env::var_os("SKYFORGE_TEST_RUNTIME").as_deref() == Some("1".as_ref())
        && (eligible(config)
            || (cfg!(target_os = "linux")
                && config.opts.target_triple.to_string() == "x86_64-unknown-linux-gnu"
                && config.opts.cg.link_args.is_empty()
                && !config.opts.cg.rpath
                && env::var_os("SKYFORGE_MOLD").is_none()
                && standard_link(config)))
    {
        runtime::configure(config, trace);
    }
    if select_lld {
        // Only the Microsoft linker owns a compatible incremental database.
        return false;
    }
    // With NOREF the test image can grow several-fold. Paying for its first
    // launch after every edit can cost more than an incremental link saves.
    // Decide before modifying the linker args or creating any aliases.
    match env::var_os("SKYFORGE_MSVC_INCREMENTAL")
        .as_deref()
        .and_then(|v| v.to_str())
    {
        Some("1") if config.opts.test => {
            if trace {
                eprintln!("skyforge: msvc compact_test=1");
            }
            return false;
        }
        Some("1" | "force") => {}
        _ => return false,
    }
    if !eligible(config) {
        return false;
    }
    // LINK ignores /INCREMENTAL with rustc's normal /OPT:REF or ICF.
    // Only this explicit development opt-in changes dead-code elimination.
    config.opts.cg.link_args.extend(ARGS.map(str::to_owned));
    if trace {
        config.opts.cg.link_args.push("/VERBOSE:INCR".into());
        // For explicit pass diagnostics, surface LINK's decision without
        // applying -Wlinker-info to the full dependency graph via RUSTFLAGS.
        if config.opts.test
            && env::var_os("SKYFORGE_TIME_PASSES").as_deref() == Some("1".as_ref())
            && !config
                .opts
                .lint_opts
                .iter()
                .any(|(name, _)| name == "linker_info" || name == "linker-info")
        {
            extern crate rustc_lint_defs;
            config
                .opts
                .lint_opts
                .push(("linker_info".into(), rustc_lint_defs::Level::Warn));
        }
    }
    true
}

fn eligible(config: &Config) -> bool {
    let opts = &config.opts;
    cfg!(all(windows, target_env = "msvc"))
        && opts.target_triple.to_string() == "x86_64-pc-windows-msvc"
        && opts.cg.link_args.iter().all(|arg| {
            matches!(arg.as_str(), "/MANIFEST:EMBED" | "/WX") || arg.starts_with("/MANIFESTINPUT:")
        })
        && env::var_os("LINK").is_none()
        && env::var_os("_LINK_").is_none()
        && standard_link(config)
}

fn standard_link(config: &Config) -> bool {
    let opts = &config.opts;
    opts.incremental.is_some()
        && (opts.test || opts.crate_types.as_slice() == [CrateType::Executable])
        && opts.output_types.contains_key(&OutputType::Exe)
        && !opts.output_types.contains_key(&OutputType::Object)
        && !opts.cg.save_temps
        && !opts.cg.linker_plugin_lto.enabled()
        && opts.cg.linker_features == Default::default()
        && !opts.unstable_opts.link_only
        && !opts.unstable_opts.no_link
        && opts.unstable_opts.temps_dir.is_none()
        && !opts.unstable_opts.export_executable_symbols
        && opts.unstable_opts.sanitizer.is_empty()
        && opts.cg.linker.is_none()
        && opts.cg.linker_flavor.is_none()
        && opts.unstable_opts.pre_link_args.is_empty()
}

// Mirror rustc_codegen_ssa::back::{metadata::create_object_file,
// link::add_linked_symbol_object} for x64 COFF executables without exports.
// Their private helper always uses a random temporary directory. LINK sees
// the new symbols.o as an added object and abandons every incremental link.
#[cfg(all(windows, target_env = "msvc"))]
fn symbols_object(symbols: &[(String, SymbolExportKind)]) -> Option<Vec<u8>> {
    use self::object::{
        write::*, Architecture, BinaryFormat, Endianness, SectionKind, SymbolFlags, SymbolKind,
        SymbolScope,
    };
    let mut file = Object::new(BinaryFormat::Coff, Architecture::X86_64, Endianness::Little);
    file.set_mangling(Mangling::None);
    file.add_symbol(Symbol {
        name: b"@feat.00".to_vec(),
        value: 0,
        size: 0,
        kind: SymbolKind::Data,
        scope: SymbolScope::Compilation,
        weak: false,
        section: SymbolSection::Absolute,
        flags: SymbolFlags::None,
    });
    file.add_section(Vec::new(), b".text".to_vec(), SectionKind::Text);
    for (name, kind) in symbols {
        file.add_symbol(Symbol {
            name: name.as_bytes().to_vec(),
            value: 0,
            size: 0,
            kind: match kind {
                SymbolExportKind::Text => SymbolKind::Text,
                SymbolExportKind::Data => SymbolKind::Data,
                SymbolExportKind::Tls => SymbolKind::Tls,
            },
            scope: SymbolScope::Unknown,
            weak: false,
            section: SymbolSection::Undefined,
            flags: SymbolFlags::None,
        });
    }
    file.write().ok()
}

#[cfg(all(windows, target_env = "msvc"))]
fn stabilize_symbols(modules: &mut CompiledModules, info: &mut CrateInfo) -> Option<()> {
    use std::io::Write;
    let symbols = info.linked_symbols.get_mut(&CrateType::Executable)?;
    if symbols.is_empty() {
        return None;
    }
    let first = modules.modules.first()?.object.as_ref()?;
    let stem = first
        .file_name()?
        .to_str()?
        .strip_suffix(".sf.o")?
        .rsplit_once('.')?
        .0;
    let path = first.with_file_name(format!("{stem}.sf.symbols.o"));
    let bytes = symbols_object(symbols)?;
    let mut file = fs::File::create_new(&path).ok()?;
    if file.write_all(&bytes).is_err() {
        drop(file);
        let _ = fs::remove_file(&path);
        return None;
    }
    drop(file);
    // Preserve original object ordering and let rustc clean up. Until the
    // write succeeds, rustc retains its normal symbol list and fallback.
    modules.modules.insert(
        0,
        CompiledModule {
            name: "symbols".to_owned(),
            kind: ModuleKind::Regular,
            object: Some(path),
            global_asm_object: None,
            dwarf_object: None,
            bytecode: None,
            assembly: None,
            llvm_ir: None,
        },
    );
    symbols.clear();
    Some(())
}

// Only move rustc's temporary name. Never replace a name held by another
// invocation. An unchanged work product can have other names in rustc's
// old and new session directories. They must keep their original identity.
#[cfg(all(windows, target_env = "msvc"))]
#[allow(unsafe_code)]
fn move_if_vacant(from: &Path, to: &Path) -> bool {
    extern crate windows;
    use std::os::windows::ffi::OsStrExt;
    use windows::{
        core::PCWSTR,
        Win32::Storage::FileSystem::{MoveFileExW, MOVE_FILE_FLAGS},
    };
    let wide = |path: &Path| {
        let mut text: Vec<_> = path.as_os_str().encode_wide().collect();
        if text.contains(&0) {
            return None;
        }
        text.push(0);
        Some(text)
    };
    let (Some(source), Some(destination)) = (wide(from), wide(to)) else {
        return false;
    };
    // SAFETY: Both NUL-terminated UTF-16 buffers remain live and immutable
    // for the call. Zero flags forbid replacement and cross-volume copying.
    unsafe {
        MoveFileExW(
            PCWSTR(source.as_ptr()),
            PCWSTR(destination.as_ptr()),
            MOVE_FILE_FLAGS(0),
        )
        .is_ok()
    }
}

#[cfg(not(all(windows, target_env = "msvc")))]
fn stabilize_object(_: &Path) -> Option<std::path::PathBuf> {
    None
}

#[cfg(all(test, windows, target_env = "msvc"))]
#[test]
fn moving_a_temporary_does_not_replace_a_peer_or_detach_the_cache() {
    use std::time::Duration;
    let stamp = SystemTime::now()
        .duration_since(SystemTime::UNIX_EPOCH)
        .unwrap();
    let dir = env::temp_dir().join(format!(
        "sf object-{}-{}",
        std::process::id(),
        stamp.as_nanos()
    ));
    fs::create_dir(&dir).unwrap();
    let cache = dir.join("cache.o");
    let work = dir.join("π.session.rcgu.o");
    let ready = dir.join("π.sf.o");
    fs::write(&cache, b"cached").unwrap();
    fs::hard_link(&cache, &work).unwrap();
    fs::write(&ready, b"peer").unwrap();
    assert!(!move_if_vacant(&work, &ready));
    assert_eq!(fs::read(&ready).unwrap(), b"peer");
    assert_eq!(fs::read(&work).unwrap(), b"cached");
    fs::remove_file(&ready).unwrap();
    let f = fs::OpenOptions::new().write(true).open(&work).unwrap();
    let t = SystemTime::UNIX_EPOCH + Duration::from_secs(1_650_000_000);
    f.set_modified(t).unwrap();
    assert_eq!(stabilize_object(&work), None);
    let precise = t + Duration::from_micros(1234);
    f.set_modified(precise).unwrap();
    drop(f);
    assert_eq!(stabilize_object(&work).as_ref(), Some(&ready));
    assert!(!work.exists());
    assert_eq!(ready.metadata().unwrap().modified().unwrap(), precise);
    fs::write(&ready, b"same file").unwrap();
    assert_eq!(fs::read(&cache).unwrap(), b"same file");
    fs::remove_file(&ready).unwrap();
    fs::remove_file(&cache).unwrap();
    fs::remove_dir(&dir).unwrap();
}

#[cfg(all(windows, target_env = "msvc"))]
fn stabilize_object(path: &Path) -> Option<std::path::PathBuf> {
    // Preserve the immutable work product's native timestamp. LINK uses
    // timestamps to detect edits. Keep the unique filename on coarse clocks,
    // future timestamps, failed moves or existing aliases (including
    // abandoned or concurrent links). Never open a pre-existing alias.
    let modified = path.metadata().ok()?.modified().ok()?;
    let nanos = modified
        .duration_since(SystemTime::UNIX_EPOCH)
        .ok()?
        .subsec_nanos();
    if nanos.is_multiple_of(10_000_000) || modified > SystemTime::now() {
        return None;
    }
    // OutputFilenames::temp_path_ext_for_cgu appends a random invocation
    // component before .rcgu.o for every incremental compiler process.
    let (stem, _) = path
        .file_name()?
        .to_str()?
        .strip_suffix(".rcgu.o")?
        .rsplit_once('.')?;
    let stable = path.with_file_name(format!("{stem}.sf.o"));
    move_if_vacant(path, &stable).then_some(stable)
}

pub fn prepare(
    sess: &Session,
    mut modules: CompiledModules,
    info: &mut CrateInfo,
    trace: bool,
) -> CompiledModules {
    if !sess.target.is_like_msvc || info.crate_types.as_slice() != [CrateType::Executable] {
        return modules;
    }
    let start = trace.then(std::time::Instant::now);
    let mut linked = 0;
    for module in modules
        .modules
        .iter_mut()
        .chain(&mut modules.allocator_module)
    {
        let Some(path) = &mut module.object else {
            continue;
        };
        if let Some(stable) = stabilize_object(path) {
            *path = stable;
            linked += 1;
        }
    }
    #[cfg(all(windows, target_env = "msvc"))]
    stabilize_symbols(&mut modules, info);
    #[cfg(all(windows, target_env = "msvc", target_arch = "x86_64"))]
    if sess.opts.test
        && env::var_os("SKYFORGE_TEST_RUNTIME").as_deref() == Some("1".as_ref())
        && runtime::import::stabilize(sess, &modules, info).is_some()
        && trace
    {
        eprintln!("skyforge: msvc stable_import=1");
    }
    if let Some(start) = start {
        eprintln!(
            "skyforge: msvc stable_objects={linked} prepare_link_us={}",
            start.elapsed().as_micros()
        );
    }
    modules
}

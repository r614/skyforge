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
use std::{env, fs, path::Path, time::SystemTime};

const ARGS: [&str; 2] = ["/OPT:NOREF,NOICF", "/INCREMENTAL"];

#[cfg(all(windows, target_env = "msvc", target_arch = "x86_64"))]
#[path = "link_runtime.rs"]
pub(crate) mod runtime;

pub fn configure(config: &mut Config, trace: bool) -> bool {
    #[cfg(all(windows, target_env = "msvc", target_arch = "x86_64"))]
    if config.opts.test
        && env::var_os("SKYFORGE_TEST_RUNTIME").as_deref() == Some("1".as_ref())
        && eligible(config)
    {
        runtime::configure(config, trace);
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
    }
    true
}

fn eligible(config: &Config) -> bool {
    let opts = &config.opts;
    cfg!(all(windows, target_env = "msvc"))
        && opts.target_triple.to_string() == "x86_64-pc-windows-msvc"
        && opts.incremental.is_some()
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
        && opts.cg.link_args.iter().all(|arg| {
            matches!(arg.as_str(), "/MANIFEST:EMBED" | "/WX") || arg.starts_with("/MANIFESTINPUT:")
        })
        && opts.unstable_opts.pre_link_args.is_empty()
        && env::var_os("LINK").is_none()
        && env::var_os("_LINK_").is_none()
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

fn stabilize_object(path: &Path) -> Option<std::path::PathBuf> {
    // Preserve the immutable work product's native timestamp. LINK uses
    // timestamps to detect edits. Keep the unique filename on coarse clocks,
    // future timestamps, unavailable hard links or existing aliases (including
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
    fs::hard_link(path, &stable).ok()?;
    if fs::remove_file(path).is_err() {
        let _ = fs::remove_file(&stable);
        return None;
    }
    Some(stable)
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
    if trace {
        eprintln!("skyforge: msvc stable_objects={linked}");
    }
    modules
}

//! Link the invariant part of Rust test harnesses once per compiler.
//! Keep Cargo's executable, argv, process and test isolation unchanged.
extern crate rustc_ast;
extern crate rustc_crate_store;
extern crate sha2;

#[cfg(windows)]
#[path = "link_import.rs"]
pub(super) mod import;

use self::rustc_ast::expand::allocator::AllocatorKind;
use self::rustc_crate_store::LinkagePreference;
use self::sha2::{Digest, Sha256};
use rustc_codegen_ssa::CrateInfo;
use rustc_interface::interface::Config;
use rustc_middle::{
    middle::dependency_format::{Dependencies, DependencyList, Linkage},
    ty::TyCtxt,
};
use rustc_session::{
    config::{ExternEntry, ExternLocation, Externs, InstrumentCoverage, LtoCli, OutputType},
    utils::CanonicalizedPath,
};
use rustc_span::{sym, Symbol};
use rustc_structures::CrateType;
use std::{
    collections::BTreeMap,
    env, fs, io,
    io::{Read, Write},
    path::{Path, PathBuf},
    sync::{Arc, OnceLock},
};

const ID: &str = env!("SKYFORGE_COMPILER_ID");

fn runtime_name() -> String {
    format!("sf_test_v2_{}", &ID[..16])
}

fn library(name: &str) -> String {
    if cfg!(windows) {
        format!("{name}.dll")
    } else {
        format!("lib{name}.so")
    }
}

type Formats = for<'tcx> fn(TyCtxt<'tcx>, ()) -> Arc<Dependencies>;
static COMPILER_FORMATS: OnceLock<Formats> = OnceLock::new();

pub(super) fn configure(config: &mut Config, trace: bool) {
    let opts = &mut config.opts;
    if !matches!(opts.cg.lto, LtoCli::No | LtoCli::Unspecified)
        || !matches!(opts.cg.instrument_coverage, InstrumentCoverage::No)
        || opts.cg.profile_generate.enabled()
        || opts.cg.profile_use.is_some()
        || opts.cg.prefer_dynamic
        || opts.cg.panic.is_some()
        || opts.cg.target_feature.contains("crt-static")
        || opts.sysroot.explicit.is_some()
        || config.override_queries.is_some()
        || config.output_file.is_some()
        || opts.output_types.contains_explicit_name(&OutputType::Exe)
        || opts.externs.get("std").is_some()
        || opts.externs.get("test").is_some()
    {
        return;
    }
    let Some(out) = config.output_dir.as_deref() else {
        return;
    };
    let name = runtime_name();
    if opts.externs.get(&name).is_some() {
        return;
    }
    let started = trace.then(std::time::Instant::now);
    let rlib = match prepare(&name, out) {
        Ok(rlib) => rlib,
        Err(error) => {
            if trace {
                eprintln!("skyforge: test_runtime unavailable: {error}");
            }
            return;
        }
    };
    if let Some(started) = started {
        eprintln!(
            "skyforge: measurements runtime_check_us={}",
            started.elapsed().as_micros()
        );
    }
    // Cargo must re-evaluate a harness when its runtime disappears, and
    // returning to ordinary Cargo must restore standard linking.
    let deployed = out.join(library(&name));
    let prior = config.track_state.take();
    config.track_state = Some(Box::new(move |sess| {
        if let Some(track) = prior {
            track(sess);
        }
        sess.file_depinfo
            .borrow_mut()
            .insert(Symbol::intern(&deployed.to_string_lossy()));
        sess.env_depinfo.borrow_mut().insert((
            Symbol::intern("SKYFORGE_TEST_RUNTIME"),
            Some(Symbol::intern("1")),
        ));
        sess.env_depinfo.borrow_mut().insert((
            Symbol::intern("SKYFORGE_MSVC_INCREMENTAL"),
            env::var("SKYFORGE_MSVC_INCREMENTAL")
                .ok()
                .map(|v| Symbol::intern(&v)),
        ));
    }));
    let mut externs: BTreeMap<_, _> = opts
        .externs
        .iter()
        .map(|(k, v)| (k.clone(), v.clone()))
        .collect();
    // Externs alone are untracked. Isolate runtime-enabled incremental state.
    opts.cg.metadata.push(name.clone());
    // Keep the DLL out of rustc's ordinary search over all dylibs. A project
    // with a transitive Rust dylib may need the dynamic system std instead.
    externs.insert(
        name,
        ExternEntry {
            location: ExternLocation::ExactPaths(
                [CanonicalizedPath::new(rlib)].into_iter().collect(),
            ),
            is_private_dep: true,
            add_prelude: false,
            nounused_dep: true,
            force: true,
        },
    );
    opts.externs = Externs::new(externs);
    config.override_queries = Some(|_sess, providers| {
        #[cfg(skyforge_partition)]
        crate::install_partition(_sess, providers);
        let query = &mut providers.queries.dependency_formats;
        let original = *COMPILER_FORMATS.get_or_init(|| *query);
        if std::ptr::fn_addr_eq(*query, original) {
            *query = choose_formats;
        }
    });
}

fn choose_formats(tcx: TyCtxt<'_>, key: ()) -> Arc<Dependencies> {
    let mut formats = COMPILER_FORMATS.get().unwrap()(tcx, key);
    let Some(list) = formats.get(&CrateType::Executable) else {
        return formats;
    };
    let shared = split(tcx, list);
    if env::var_os("SKYFORGE_TRACE").is_some() {
        eprintln!(
            "skyforge: test_runtime shared={}",
            u8::from(shared.is_some())
        );
    }
    if let Some(selected) = shared {
        Arc::make_mut(&mut formats).insert(CrateType::Executable, selected);
    }
    formats
}

/// Start with rustc's own checked, static graph. Only change the locations of
/// crates already in that graph. The DLL metadata specifies exactly which
/// crates it includes, and the compiler verifies their dependency hashes.
fn split(tcx: TyCtxt<'_>, list: &DependencyList) -> Option<DependencyList> {
    // A Rust dylib owns its allocator shim. Using it in a program with a
    // custom global allocator silently bypasses the program's allocator.
    if tcx.allocator_kind(()) != Some(AllocatorKind::Default)
        || tcx.sess.crt_static(Some(CrateType::Executable))
        || list
            .iter()
            .any(|l| !matches!(l, Linkage::Static | Linkage::NotLinked))
    {
        return None;
    }
    let name = runtime_name();
    let crates = tcx.crates(());
    let runtime = crates
        .iter()
        .copied()
        .find(|&n| tcx.crate_name(n).as_str() == name)?;
    let stdlib = crates
        .iter()
        .copied()
        .find(|&n| tcx.crate_name(n) == sym::std)?;
    let test = crates
        .iter()
        .copied()
        .find(|&n| tcx.crate_name(n) == sym::test)?;
    if !tcx.has_alloc_error_handler(stdlib) {
        return None;
    }
    let mut selected = list.clone();
    let rlib = tcx.used_crate_source(runtime).rlib.as_ref()?;
    let mut paths = tcx.sess.opts.externs.get(&name)?.files()?;
    if !paths.any(|p| p.canonicalized() == rlib || p.original() == rlib)
        || list.get(runtime) != Some(&Linkage::Static)
    {
        return None;
    }
    selected[runtime] = Linkage::Dynamic;
    for &(dep, required) in tcx.dylib_dependency_formats(runtime).iter() {
        if required != LinkagePreference::RequireStatic
            || selected.get(dep) != Some(&Linkage::Static)
        {
            return None;
        }
        selected[dep] = Linkage::IncludedFromDylib;
    }
    (selected.get(stdlib) == Some(&Linkage::IncludedFromDylib)
        && selected.get(test) == Some(&Linkage::IncludedFromDylib))
    .then_some(selected)
}

// The helper's rlib and DLL are outputs of the same compiler invocation.
// Only a successful split() assigns dynamic linkage to this rlib-only
// input. Attach its verified sibling just before the backend builds LINK's
// command line, leaving rustc's metadata and ordinary plans intact.
pub(crate) fn attach(info: &mut CrateInfo) {
    let Some(deps) = info.dependency_formats.get(&CrateType::Executable) else {
        return;
    };
    let name = runtime_name();
    for &n in &info.used_crates {
        if deps.get(n) == Some(&Linkage::Dynamic) && info.crate_name[&n].as_str() == name {
            let Some(source) = info.used_crate_source.get_mut(&n) else {
                return;
            };
            if source.dylib.is_none() {
                if let Some(rlib) = &source.rlib {
                    let dll = rlib.with_file_name(library(&name));
                    Arc::make_mut(source).dylib = Some(dll);
                }
            }
            return;
        }
    }
}

fn prepare(name: &str, out: &Path) -> io::Result<PathBuf> {
    let dir = env::current_exe()?.with_file_name(name);
    let dll = dir.join(library(name));
    let rlib = dir.join(format!("lib{name}.rlib"));
    let import = cfg!(windows).then(|| dir.join(format!("{name}.dll.lib")));
    let manifest = fs::read_to_string(dir.join("manifest"))?;
    let mut fields = manifest.lines();
    let invalid = || io::Error::other("invalid test runtime");
    if fields.next() != Some(ID) {
        return Err(invalid());
    }
    for path in [&rlib].into_iter().chain(import.iter()).chain([&dll]) {
        let digest = fields.next().ok_or_else(invalid)?;
        #[cfg(target_os = "linux")]
        if path == &dll {
            let dest = out.join(path.file_name().unwrap());
            if dest.try_exists()? && env::var_os("SKYFORGE_STREAM_RUNTIME").is_none_or(|v| v != "0")
            {
                check_installed(path, &dest, digest)?;
                continue;
            }
        }
        let data = fs::read(path)?;
        if digest != format!("{:x}", Sha256::digest(&data)) {
            return Err(invalid());
        }
        if path == &dll {
            publish(&out.join(path.file_name().unwrap()), &data, Some(path))?;
        }
    }
    Ok(rlib)
}

// The normal warm path. Check both files in full without allocating a
// second runtime-sized buffer. Never replace a conflicting project file.
#[cfg(target_os = "linux")]
fn check_installed(source: &Path, dest: &Path, digest: &str) -> io::Result<()> {
    let unexpected = || io::Error::other("unexpected runtime file in output directory");
    let mut source = fs::File::open(source)?;
    let meta = dest.symlink_metadata()?;
    if !meta.is_file() || meta.len() != source.metadata()?.len() {
        return Err(unexpected());
    }
    let mut deployed = fs::File::open(dest)?;
    let mut hasher = Sha256::new();
    let mut buf = [0; 32 * 1024];
    let mut copy = [0; 32 * 1024];
    loop {
        let n = source.read(&mut buf)?;
        if n == 0 {
            break;
        }
        deployed.read_exact(&mut copy[..n])?;
        if buf[..n] != copy[..n] {
            return Err(unexpected());
        }
        hasher.update(&buf[..n]);
    }
    if deployed.read(&mut copy[..1])? != 0 || digest != format!("{:x}", hasher.finalize()) {
        return Err(unexpected());
    }
    Ok(())
}

/// Private per-output copies let the executable run outside Cargo, avoid
/// searching the project for a DLL, and never expose the source to writes.
fn publish(dest: &Path, bytes: &[u8], source: Option<&Path>) -> io::Result<()> {
    if !dest.try_exists()? {
        fs::create_dir_all(dest.parent().unwrap())?;
        let temp = dest.with_extension(format!("sf.{}.tmp", std::process::id()));
        let mut file = fs::File::create_new(&temp)?;
        let result = file.write_all(bytes).and_then(|()| {
            if let Some(path) = source {
                file.set_modified(path.metadata()?.modified()?)
            } else {
                Ok(())
            }
        });
        drop(file);
        let install = result.and_then(|()| fs::hard_link(&temp, dest));
        let _ = fs::remove_file(temp);
        if let Err(error) = install {
            if error.kind() != io::ErrorKind::AlreadyExists {
                return Err(error);
            }
        }
    }
    let unexpected = || io::Error::other("unexpected runtime file in output directory");
    let meta = dest.symlink_metadata()?;
    if !meta.is_file() || meta.len() != bytes.len() as u64 {
        return Err(unexpected());
    }
    let mut file = fs::File::open(dest)?;
    let mut buf = [0; 32 * 1024];
    for part in bytes.chunks(buf.len()) {
        file.read_exact(&mut buf[..part.len()])?;
        if buf[..part.len()] != *part {
            return Err(unexpected());
        }
    }
    Ok(())
}

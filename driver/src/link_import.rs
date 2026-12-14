//! Keep rustc's sole indirect std import library at a stable, checked path.
//! Otherwise LINK sees a new input under a different temporary directory.
extern crate ar_archive_writer;

use self::ar_archive_writer::{write_import_library, COFFShortExport, MachineTypes};
use super::rustc_crate_store::DllImportSymbolType;
use rustc_codegen_ssa::{CompiledModules, CrateInfo, NativeLib};
use rustc_middle::middle::dependency_format::Linkage;
use rustc_session::Session;
use rustc_span::{sym, Symbol};
use rustc_structures::{CrateType, NativeLibKind};
use std::{io::Cursor, path};

pub(in crate::link) fn stabilize(
    sess: &Session,
    modules: &CompiledModules,
    info: &mut CrateInfo,
) -> Option<()> {
    // This is the exact case in the tested x64 toolchain. Keep all unfamiliar
    // library combinations with rustc's own collation and diagnostics.
    let raw = |lib: &NativeLib| matches!(lib.kind, NativeLibKind::RawDylib { .. });
    if !sess.opts.unstable_opts.link_native_libraries || info.used_libraries.iter().any(raw) {
        return None;
    }
    let deps = info.dependency_formats.get(&CrateType::Executable)?;
    let runtime = super::runtime_name();
    if !info
        .used_crates
        .iter()
        .any(|&n| deps[n] == Linkage::Dynamic && info.crate_name[&n].as_str() == runtime)
    {
        return None;
    }
    let mut imports = info
        .native_libraries
        .iter()
        .filter(|(n, _)| deps[**n] != Linkage::Static)
        .flat_map(|(&n, libs)| {
            libs.iter()
                .enumerate()
                .filter(|(_, l)| raw(l))
                .map(move |(i, l)| (n, i, l))
        });
    let (owner, index, lib) = imports.next()?;
    let [item] = lib.dll_imports.as_slice() else {
        return None;
    };
    if imports.next().is_some()
        || deps[owner] != Linkage::IncludedFromDylib
        || info.crate_name[&owner] != sym::std
        || lib.name.as_str() != "bcryptprimitives"
        || lib.verbatim
        || item.name.as_str() != "ProcessPrng"
        || item.ordinal().is_some()
        || item.symbol_type != DllImportSymbolType::Function
    {
        return None;
    }
    let last = *info.used_crates.last()?;
    if owner == last
        || Some(last) != info.compiler_builtins
        || !info.native_libraries.contains_key(&last)
    {
        return None;
    }
    let out = modules.modules.first()?.object.as_ref()?.parent()?;
    let path = path::absolute(out.join(format!("{runtime}_indirect.lib"))).ok()?;
    let name = Symbol::intern(path.to_str()?);
    let mut bytes = Cursor::new(Vec::new());
    let export = COFFShortExport {
        name: item.name.to_string(),
        ext_name: None,
        symbol_name: None,
        import_name: None,
        export_as: None,
        ordinal: 0,
        noname: false,
        data: false,
        private: false,
        constant: false,
    };
    // Same writer, name, target and options as the pinned rustc for x64.
    write_import_library(
        &mut bytes,
        "bcryptprimitives.dll",
        &[export],
        MachineTypes::AMD64,
        false,
        true,
        &[],
    )
    .ok()?;
    super::publish(&path, bytes.get_ref(), None).ok()?;

    // For IncludedFromDylib crates the static pass is disabled and the
    // dynamic pass skips LinkArg. This preserves the slot and surrounding
    // duplicate-library boundaries without emitting any extra argument.
    info.native_libraries[&owner][index].kind = NativeLibKind::LinkArg;
    // Rustc normally appends the raw-dylib .lib after all native libraries.
    // Append it to the last crate's dynamic pass at exactly that position.
    info.native_libraries[&last].push(NativeLib {
        name,
        kind: NativeLibKind::Dylib { as_needed: None },
        cfg: None,
        verbatim: true,
        dll_imports: Vec::new(),
    });
    Some(())
}

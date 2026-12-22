//! Linux GDB sections ask whether each upstream crate has an rlib or
//! rmeta in every CGU. An absolute checkout path in used_crate_source
//! would invalidate *every* such CGU after a fork, even when both
//! files, all of their crate hashes and every visualizer are identical.
//! Keep the query and its ordinary stable hash. Spell local static paths
//! relative to the crate root, then restore rustc's own Arcs for linking.
extern crate rustc_crate_store;

use self::rustc_crate_store::CrateSource;
use rustc_codegen_ssa::CrateInfo;
use rustc_middle::{ty::TyCtxt, util::Providers};
use rustc_session::config::{DebugInfo, LtoCli, Options};
use rustc_span::def_id::CrateNum;
use std::{
    env,
    path::{Component, Path, PathBuf},
    sync::{Arc, OnceLock},
};

type Source = Arc<CrateSource>;
type Lookup = for<'tcx> fn(TyCtxt<'tcx>, CrateNum) -> Source;

// Only the pinned compiler function survives a compiler session.
static ORIGINAL: OnceLock<Lookup> = OnceLock::new();

#[derive(Default)]
pub struct Archives {
    provider: OnceLock<Lookup>,
    sources: OnceLock<Vec<(CrateNum, Source)>>,
}

// The prepared Cargo stores each unit in PROFILE/build/PKG/HASH/out.
// Only consider sibling units from our own private profile. In
// particular, never rebase a prelinked runtime or a toolchain path
// just because somebody installed it below target/skyforge.
fn profile_build(out: &Path) -> Option<&Path> {
    let hash = out.parent()?.file_name()?.as_encoded_bytes();
    let build = out.ancestors().nth(3)?;
    (out.ends_with("out")
        && hash.len() == 16
        && hash.iter().all(u8::is_ascii_hexdigit)
        && build.ends_with("build")
        && build.starts_with("target/skyforge"))
    .then_some(build)
}

fn relative<'a>(cwd: &Path, build: &Path, path: &'a Path) -> Option<&'a Path> {
    let name = path.strip_prefix(cwd).ok()?;
    (profile_build(name.parent()?)? == build
        && name.components().all(|c| matches!(c, Component::Normal(_)))
        && cwd.join(name).as_os_str() == path.as_os_str())
    .then_some(name)
}

fn lookup(tcx: TyCtxt<'_>, id: CrateNum) -> Source {
    let original = (ORIGINAL.get().unwrap())(tcx, id);
    if original.dylib.is_some()
        || original.sdylib_interface.is_some()
        || tcx.sess.binary_dep_depinfo()
    {
        return original;
    }
    let Some(cwd) = tcx.sess.opts.working_dir.local_path() else {
        return original;
    };
    let Some(build) = tcx.sess.io.output_dir.as_deref().and_then(profile_build) else {
        return original;
    };
    let map = |p: &Option<PathBuf>| {
        p.as_deref()
            .and_then(|p| relative(cwd, build, p))
            .map(Path::to_owned)
    };
    let rlib = map(&original.rlib);
    let rmeta = map(&original.rmeta);
    if rlib.is_none() && rmeta.is_none() {
        return original;
    }
    Arc::new(CrateSource {
        rlib: rlib.or_else(|| original.rlib.clone()),
        rmeta: rmeta.or_else(|| original.rmeta.clone()),
        dylib: None,
        sdylib_interface: None,
    })
}

impl Archives {
    pub fn enabled(opts: &Options) -> bool {
        opts.test
            && opts.debuginfo != DebugInfo::None
            && opts.incremental.is_some()
            // Cross-crate LTO opens a separate list of archives before
            // link(). On this target the default only permits local LTO.
            && matches!(opts.cg.lto, LtoCli::Unspecified | LtoCli::No)
            && !opts.cg.linker_plugin_lto.enabled()
            && !opts.unstable_opts.no_link
            && !opts.unstable_opts.link_only
            && opts.unstable_opts.remap_cwd_prefix.as_deref() == Some(Path::new("/skyforge/src"))
            && env::var_os("SKYFORGE_INTERNAL_SESSION_SHARE").as_deref() == Some("1".as_ref())
            && env::var_os("SKYFORGE_RELATIVE_ARCHIVES").is_none_or(|value| value == "1")
    }

    pub fn install(&self, providers: &mut Providers) {
        let get = providers.extern_queries.used_crate_source;
        if std::ptr::fn_addr_eq(*ORIGINAL.get_or_init(|| get), get) {
            self.provider.get_or_init(|| get);
            providers.extern_queries.used_crate_source = lookup;
        }
    }

    // This compiler's original provider only clones cdata.source. Read
    // those same Arcs before TyCtxt goes away. Do not retain crate data,
    // query keys or any path from another invocation in the worker.
    pub fn remember(&self, tcx: TyCtxt<'_>) {
        let Some(original) = self.provider.get() else {
            return;
        };
        self.sources.get_or_init(|| {
            tcx.dep_graph.with_ignore(|| {
                tcx.crates(())
                    .iter()
                    .filter_map(|&id| {
                        let source = tcx.used_crate_source(id);
                        if !source.paths().any(|p| p.starts_with("target/skyforge")) {
                            return None;
                        }
                        let exact = original(tcx, id);
                        (!Arc::ptr_eq(source, &exact)).then_some((id, exact))
                    })
                    .collect()
            })
        });
    }

    pub fn restore(&self, info: &mut CrateInfo, trace: bool) {
        let mut count = 0;
        for (id, original) in self.sources.get().into_iter().flatten() {
            if let Some(input) = info.used_crate_source.get_mut(id) {
                *input = Arc::clone(original);
                count += 1;
            }
        }
        if trace {
            eprintln!("skyforge: link original_archives={count}");
        }
    }
}

//! Compiler policies selected by the tracked Cargo metadata argument.
//! No environment read here. A build script can change rustc's environment
//! after Cargo has decided which artifact and incremental directory to use.
extern crate rustc_abi;
extern crate rustc_hir as hir;
use super::library_marker::{BOTH, DATA, OUTLINE};
use rustc_attr_ir::{InlineAttr, OptimizeAttr};
use rustc_middle::{middle::codegen_fn_attrs::CodegenFnAttrs, queries::Providers, ty::TyCtxt};
use rustc_session::config::{OptLevel, Options};
use rustc_structures::CrateType;
use std::sync::{
    atomic::{AtomicUsize, Ordering::Relaxed},
    OnceLock,
};

#[derive(Default, Clone, Copy)]
pub struct Policy {
    pub data: bool,
    outline: bool,
}

impl Policy {
    pub fn from_options(opts: &Options) -> Self {
        let [marker, hash] = opts.cg.metadata.as_slice() else {
            return Self::default();
        };
        if hash.len() != 16
            || !hash.bytes().all(|b| b.is_ascii_hexdigit())
            || opts.test
            || opts.incremental.is_none()
            || opts.optimize == OptLevel::No
            || !matches!(opts.crate_types.as_slice(), [CrateType::Rlib])
            || opts.unstable_opts.codegen_backend.is_some()
        {
            return Self::default();
        }
        let is = |key: &str| key.strip_prefix("metadata=") == Some(marker.as_str());
        Self {
            data: is(DATA) || is(BOTH),
            outline: is(OUTLINE) || is(BOTH),
        }
    }

    pub fn install(self, providers: &mut Providers) {
        if self.data {
            super::literal::install(providers);
        }
        if self.outline {
            let provider = providers.codegen_fn_attrs;
            if std::ptr::fn_addr_eq(*ATTRS.get_or_init(|| provider), provider) {
                providers.codegen_fn_attrs = codegen_attrs;
            }
        }
    }
}

type Provider = for<'tcx> fn(TyCtxt<'tcx>, hir::def_id::LocalDefId) -> CodegenFnAttrs;
static ATTRS: OnceLock<Provider> = OnceLock::new();
static OUTLINED: AtomicUsize = AtomicUsize::new(0);

pub fn report() {
    let count = OUTLINED.swap(0, Relaxed);
    if count != 0 {
        eprintln!("skyforge: measurements outlined={count}");
    }
}

// Make the definition the unit of change instead of allowing each test
// and downstream instantiation to absorb its body. Rustc still owns mono
// item collection, symbol visibility, emission and dependency validation.
// Use HIR only. Asking for MIR during this query would introduce a cycle.
fn codegen_attrs(tcx: TyCtxt<'_>, id: hir::def_id::LocalDefId) -> CodegenFnAttrs {
    let mut attrs = ATTRS.get().unwrap()(tcx, id);
    if !matches!(attrs.inline, InlineAttr::Hint | InlineAttr::None)
        || !attrs.flags.is_empty()
        || !matches!(attrs.optimize, OptimizeAttr::Default)
        || attrs.contains_extern_indicator()
        || !attrs.target_features.is_empty()
        || attrs.link_section.is_some()
        || attrs.instruction_set.is_some()
        || !matches!(
            tcx.def_kind(id),
            hir::def::DefKind::Fn | hir::def::DefKind::AssocFn
        )
    {
        return attrs;
    }
    let node = tcx.hir_node_by_def_id(id);
    if !matches!(node, hir::Node::Item(_) | hir::Node::ImplItem(_)) {
        return attrs;
    }
    let Some(sig) = node.fn_sig() else {
        return attrs;
    };
    let header = sig.header;
    if header.is_async()
        || !header.is_safe()
        || header.abi != rustc_abi::ExternAbi::Rust
        || !matches!(header.constness, hir::Constness::NotConst)
    {
        return attrs;
    }
    // Preserve small accessors. Non-generic functions without a hint are
    // already separate under rustc's incremental cross-crate policy.
    let generic = node.generics().is_some_and(|params| {
        params
            .params
            .iter()
            .any(|p| !matches!(p.kind, hir::GenericParamKind::Lifetime { .. }))
    });
    if !generic && !matches!(attrs.inline, InlineAttr::Hint) {
        return attrs;
    }
    if let Some(body) = tcx.hir_maybe_body_owned_by(id) {
        if matches!(body.value.kind, hir::ExprKind::Block(block, _) if block.stmts.len() >= 2) {
            attrs.inline = InlineAttr::Never;
            OUTLINED.fetch_add(1, Relaxed);
        }
    }
    attrs
}

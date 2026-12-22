//! A typed alternative for a returned slice. In the source-equivalent
//! block below the final expression retains its original type constraints.
//!
//!     static DATA: &(usize, usize) = &(2, 8);
//!     let candidate = DATA.0..DATA.1;
//!     2..8
//!
//! The THIR provider selects the local only for an exact type match.
//! Its initializer, borrows, source locations and lifetime scopes stay
//! where rustc placed them. Nothing survives the current query except
//! the original provider's function pointer.
extern crate rustc_hir as hir;
use super::{bind, expression, primitive, ty};
use rustc_ast::{ast::*, token};
use rustc_middle::{queries::thir_body, thir, ty::TyCtxt};
use rustc_span::{sym, Ident, Symbol};
use std::sync::OnceLock;

const BOUNDS: &str = "__SKYFORGE_BOUNDS";
// Not spellable as a source identifier, even with a raw identifier.
const LOCAL: &str = "__skyforge#range";

fn bound(expr: &Expr) -> Option<token::Lit> {
    let ExprKind::Lit(lit) = expr.kind else {
        return None;
    };
    if !expr.attrs.is_empty()
        || expr.span.from_expansion()
        || !matches!(lit.kind, token::LitKind::Integer)
        || lit.suffix.is_some_and(|s| s != sym::usize)
        || lit.symbol.as_str().parse::<u16>().is_err()
    {
        return None;
    }
    Some(lit)
}

// Only a direct immutable borrow with two small, literal, exclusive
// bounds. Leave inclusive ranges, computed endpoints and macros alone.
pub(super) fn prepare(index: &mut Expr) {
    if !index.attrs.is_empty() || index.span.from_expansion() {
        return;
    }
    let ExprKind::Index(_, range, _) = &mut index.kind else {
        return;
    };
    let ExprKind::Range(Some(lo), Some(hi), RangeLimits::HalfOpen) = &range.kind else {
        return;
    };
    let (Some(start), Some(end)) = (bound(lo), bound(hi)) else {
        return;
    };
    let span = range.span;
    if !range.attrs.is_empty() || span.from_expansion() {
        return;
    }
    let ident = Ident::new(Symbol::intern(BOUNDS), span);
    let inner = ty(
        span,
        TyKind::Tup(
            [primitive(span, sym::usize), primitive(span, sym::usize)]
                .into_iter()
                .collect(),
        ),
    );
    let pair = expression(
        span,
        ExprKind::Tup(
            [start, end]
                .map(|lit| expression(span, ExprKind::Lit(lit)))
                .into_iter()
                .collect(),
        ),
    );
    let value = expression(
        span,
        ExprKind::AddrOf(BorrowKind::Ref, Mutability::Not, pair),
    );
    let field = |name| {
        Some(expression(
            span,
            ExprKind::Field(
                expression(span, ExprKind::Path(None, Path::from_ident(ident))),
                Ident::new(Symbol::intern(name), span),
            ),
        ))
    };
    let read = expression(
        span,
        ExprKind::Range(field("0"), field("1"), RangeLimits::HalfOpen),
    );
    let original = range.clone();
    range.tokens = None;
    bind(
        range,
        ident,
        inner,
        value,
        read,
        Some((Ident::new(Symbol::intern(LOCAL), span), original)),
    );
}

type Lower = for<'tcx> fn(TyCtxt<'tcx>, thir_body::Key<'tcx>) -> thir_body::Value<'tcx>;
static LOWER: OnceLock<Lower> = OnceLock::new();

pub(crate) fn install(providers: &mut rustc_middle::queries::Providers) {
    let provider = providers.thir_body;
    if std::ptr::fn_addr_eq(*LOWER.get_or_init(|| provider), provider) {
        providers.thir_body = lower;
    }
}

// Run upstream type checking first. In particular a custom Index<Range<i32>>
// must not become an Index<Range<usize>> merely because both endpoints fit.
// Keep both scopes intact. Refer to the typed local from the original
// tail position only inside the fresh, unpublished provider result.
fn lower<'tcx>(tcx: TyCtxt<'tcx>, key: thir_body::Key<'tcx>) -> thir_body::Value<'tcx> {
    let (original, root) = LOWER.get().unwrap()(tcx, key)?;
    let sites: Vec<_> = {
        let body = original.borrow();
        body.blocks
            .iter()
            .filter_map(|block| {
                let [stmt] = *block.stmts else { return None };
                let tail = block.expr?;
                let thir::StmtKind::Let {
                    initializer: Some(read),
                    ref pattern,
                    hir_id,
                    span,
                    ..
                } = body.stmts[stmt].kind
                else {
                    return None;
                };
                if span != block.span
                    || span.from_expansion()
                    || ![read, tail].iter().all(|&id| {
                        let site = body.exprs[id].span;
                        site.source_equal(span)
                            && site.is_desugaring(rustc_span::DesugaringKind::RangeExpr)
                    })
                    || body.exprs[tail].ty != body.exprs[read].ty
                {
                    return None;
                }
                let hir::Node::Block(source) = tcx.hir_node(hir::HirId {
                    owner: hir_id.owner,
                    local_id: block.region_scope.local_id,
                }) else {
                    return None;
                };
                let [item, witness] = source.stmts else {
                    return None;
                };
                let hir::StmtKind::Item(data) = item.kind else {
                    return None;
                };
                let hir::StmtKind::Let(local) = witness.kind else {
                    return None;
                };
                if local.hir_id != hir_id
                    || item.span != span
                    || !matches!(tcx.hir_item(data).kind, hir::ItemKind::Static(..))
                    || tcx.item_name(data.owner_id.to_def_id()).as_str() != BOUNDS
                {
                    return None;
                }
                let thir::PatKind::Binding {
                    name,
                    var,
                    ty,
                    mode: BindingMode::NONE,
                    subpattern: None,
                    ..
                } = pattern.kind
                else {
                    return None;
                };
                let thir::ExprKind::Scope { value, .. } = body.exprs[tail].kind else {
                    return None;
                };
                if name.as_str() != LOCAL
                    || var.0 != local.pat.hir_id
                    || ty != body.exprs[value].ty
                    || !matches!(body.exprs[value].kind, thir::ExprKind::Adt(_))
                {
                    return None;
                }
                Some((value, var))
            })
            .collect()
    };
    if sites.is_empty() {
        return Ok((original, root));
    }
    if std::env::var_os("SKYFORGE_TRACE").is_some() {
        eprintln!("skyforge: measurements typed_ranges={}", sites.len());
    }
    let mut body = original.steal();
    for (value, id) in sites {
        body.exprs[value].kind = thir::ExprKind::VarRef { id };
    }
    Ok((tcx.alloc_steal_thir(body), root))
}

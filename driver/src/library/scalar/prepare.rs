//! Create bounded, private candidates before expansion. Leave user
//! expressions, type inference, borrow scopes and operator resolution alone.
use super::{FN, TAG};
use crate::literal::{expression, primitive};
use rustc_ast::{
    ast::*,
    token,
    visit::{self, Visitor},
};
use rustc_data_structures::fx::FxHashMap;
use rustc_session::Session;
use rustc_span::{sym, Ident, Span, Symbol};

pub(in crate::library) const LIMIT: usize = 32;

pub(in crate::library) fn enabled(sess: &Session, attrs: &[Attribute]) -> bool {
    let opts = &sess.opts;
    !sess.overflow_checks()
        && !opts.debug_assertions
        && opts.debuginfo == rustc_session::config::DebugInfo::None
        && !sess.instrument_coverage()
        && !opts.cg.profile_generate.enabled()
        && opts.cg.profile_use.is_none()
        && opts.cg.profile_sample_use.is_none()
        && !opts.cg.linker_plugin_lto.enabled()
        && opts.unstable_opts.instrument_xray.is_none()
        && matches!(
            opts.unstable_opts.instrument_mcount,
            rustc_session::config::InstrumentMcount::Disabled
        )
        && sess.sanitizers().is_empty()
        && attrs
            .iter()
            .all(|a| a.has_name(sym::no_std) || allowed(sess, a))
}

pub(in crate::library) fn plain(sess: &Session, attrs: &[Attribute]) -> bool {
    attrs.iter().all(|a| allowed(sess, a))
}

// An active attribute macro must never receive the compiler's private
// declaration. Only understand a disabled, single-feature cfg_attr.
fn allowed(sess: &Session, a: &Attribute) -> bool {
    if a.is_doc_comment()
        || [
            sym::doc,
            sym::allow,
            sym::warn,
            sym::deny,
            sym::forbid,
            sym::cfg,
            sym::must_use,
        ]
        .iter()
        .any(|&s| a.has_name(s))
    {
        return true;
    }
    if a.has_name(sym::inline) {
        return a.is_word();
    }
    if !a.has_name(sym::cfg_attr) {
        return false;
    }
    let Some(items) = a.meta_item_list() else {
        return false;
    };
    items.first().is_some_and(|predicate| {
        predicate.has_name(sym::feature)
            && predicate
                .value_str()
                .is_some_and(|value| !sess.config.contains(&(sym::feature, Some(value))))
    })
}

struct Site {
    span: Span,
    op: BinOp,
    ty: Symbol,
    immediate: Option<token::Lit>,
}

// Never add an overflowing literal or a trivially out-of-range
// comparison to the private function. Assume the narrowest pointer
// width for the syntax check. The actual MIR type still has to match.
fn max_value(name: Symbol) -> Option<u128> {
    Some(match name {
        sym::u8 => u8::MAX as u128,
        sym::u16 | sym::usize => u16::MAX as u128,
        sym::u32 => u32::MAX as u128,
        sym::u64 => u64::MAX as u128,
        sym::i8 => i8::MAX as u128,
        sym::i16 | sym::isize => i16::MAX as u128,
        sym::i32 => i32::MAX as u128,
        sym::i64 => i64::MAX as u128,
        _ => return None,
    })
}

// These are syntactic hints, not type inference. A shadowed local or
// type can yield a bad candidate. Both actual MIR types must agree.
#[derive(Default)]
struct Candidates {
    hints: FxHashMap<Symbol, Symbol>,
    sites: Vec<Site>,
}

impl Candidates {
    fn hint(&mut self, pat: &Pat, ty: &Ty) {
        let PatKind::Ident(BindingMode::NONE, id, None) = pat.kind else {
            return;
        };
        let TyKind::Path(None, path) = &ty.kind else {
            return;
        };
        let Some(Ident { name, .. }) = path.as_single_argless_ident() else {
            return;
        };
        if self.hints.len() < 64 && max_value(name).is_some() {
            self.hints.insert(id.name, name);
        }
    }

    fn ty(&self, expr: &Expr) -> Option<Symbol> {
        let ExprKind::Path(None, path) = &expr.kind else {
            return None;
        };
        let id = path.as_single_argless_ident()?;
        self.hints.get(&id.name).copied()
    }

    fn site(&self, expr: &Expr) -> Option<Site> {
        let ExprKind::Binary(op, x, y) = &expr.kind else {
            return None;
        };
        use BinOpKind::*;
        if !op.node.is_comparison() && !matches!(op.node, Add | Sub | Mul | BitXor | BitOr | BitAnd)
        {
            return None;
        }
        let ty = self.ty(x)?;
        let immediate = if self.ty(y) == Some(ty) {
            None
        } else {
            let ExprKind::Lit(lit) = y.kind else {
                return None;
            };
            if !y.attrs.is_empty()
                || y.span.from_expansion()
                || lit.kind != token::LitKind::Integer
                || lit.suffix.is_some_and(|s| s != ty)
            {
                return None;
            }
            let LitKind::Int(n, _) = LitKind::from_token_lit(lit).ok()? else {
                return None;
            };
            let max = max_value(ty)?;
            let n = n.get();
            if n > max || (op.node.is_comparison() && (n == 0 || n == max)) {
                return None;
            }
            Some(lit)
        };
        Some(Site {
            span: expr.span,
            op: *op,
            ty,
            immediate,
        })
    }
}

impl<'a> Visitor<'a> for Candidates {
    fn visit_item(&mut self, _: &'a Item) {}

    fn visit_local(&mut self, local: &'a Local) {
        visit::walk_local(self, local);
        if let Some(ty) = local.ty.as_deref() {
            self.hint(&local.pat, ty);
        } else if let LocalKind::Init(value) = &local.kind {
            if let ExprKind::Cast(_, ty) = &value.kind {
                self.hint(&local.pat, ty);
            }
        }
    }

    fn visit_expr(&mut self, expr: &'a Expr) {
        if expr.span.from_expansion() || !expr.attrs.is_empty() || self.sites.len() >= 4 {
            return;
        }
        if let Some(site) = self.site(expr) {
            self.sites.push(site);
        }
        if !matches!(expr.kind, ExprKind::Closure(..) | ExprKind::ConstBlock(..)) {
            visit::walk_expr(self, expr);
        }
    }
}

pub(in crate::library) fn prepare(f: &mut Fn, budget: &mut usize) {
    let Some(block) = f.body.as_mut() else { return };
    let mut c = Candidates::default();
    for arg in &f.sig.decl.inputs {
        c.hint(&arg.pat, &arg.ty);
    }
    c.visit_block(block);
    c.sites.truncate(*budget);
    let n = c.sites.len();
    *budget -= n;
    if n > 0 {
        let mut stmts = c.sites.into_iter().map(declaration).collect::<Vec<_>>();
        stmts.extend(std::mem::take(&mut block.stmts));
        block.stmts = stmts.into_iter().collect();
    }
}

// Equivalent to let _: fn(u32, u32) -> u32 = { fn op(...) { ... } op };
// A separate block hides the item from local name resolution. Coerce
// to a function pointer so rustc records the reference in MentionedItems
// before optimizations, even if the original expression later disappears.
fn declaration(site: Site) -> Stmt {
    let Site {
        span,
        op,
        ty,
        immediate,
    } = site;
    let id = DUMMY_NODE_ID;
    let ident = |name: &str| Ident::new(Symbol::intern(name), span);
    let pat = |name| {
        Box::new(Pat {
            id,
            span,
            kind: PatKind::Ident(BindingMode::NONE, ident(name), None),
        })
    };
    let item = |kind| Stmt { id, kind, span };
    let path = |name| expression(span, ExprKind::Path(None, Path::from_ident(ident(name))));
    let param = |name| Param {
        id,
        span,
        is_placeholder: false,
        attrs: Default::default(),
        pat: pat(name),
        ty: primitive(span, ty),
    };
    let x = "__sf#x";
    let y = "__sf#y";
    let rhs = match immediate {
        Some(lit) => expression(span, ExprKind::Lit(lit)),
        None => path(y),
    };
    let output = if op.node.is_comparison() {
        sym::bool
    } else {
        ty
    };
    let body = expression(span, ExprKind::Binary(op, path(x), rhs));
    let block = |stmts| {
        Box::new(Block {
            stmts,
            id,
            span,
            rules: BlockCheckMode::Default,
        })
    };
    let f = Fn {
        defaultness: Defaultness::Implicit,
        ident: ident(FN),
        generics: Default::default(),
        sig: FnSig {
            header: FnHeader::default(),
            span,
            decl: Box::new(FnDecl {
                inputs: std::iter::once(param(x))
                    .chain(immediate.is_none().then(|| param(y)))
                    .collect(),
                output: FnRetTy::Ty(primitive(span, output)),
            }),
        },
        body: Some(block([item(StmtKind::Expr(body))].into_iter().collect())),
        contract: None,
        define_opaque: None,
        eii_impl: None,
    };
    let pointer = Box::new(Ty {
        id,
        span,
        kind: TyKind::FnPtr(Box::new(FnPtrTy {
            safety: Safety::Default,
            ext: Extern::None,
            generic_params: Default::default(),
            decl: f.sig.decl.clone(),
            decl_span: span,
        })),
    });
    let decl = Item {
        attrs: Default::default(),
        id,
        span,
        vis: Visibility {
            kind: VisibilityKind::Inherited,
            span,
        },
        kind: ItemKind::Fn(Box::new(f)),
        tokens: None,
    };
    let items = [
        item(StmtKind::Item(Box::new(decl))),
        item(StmtKind::Expr(path(FN))),
    ];
    let init = expression(
        span,
        ExprKind::Block(block(items.into_iter().collect()), None),
    );
    item(StmtKind::Let(Box::new(Local {
        id,
        span,
        pat: pat(TAG),
        ty: Some(pointer),
        kind: LocalKind::Init(init),
        attrs: Default::default(),
        super_: None,
        colon_sp: None,
        tokens: None,
    })))
}

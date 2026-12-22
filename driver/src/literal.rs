//! Development experiment for generic functions returning borrowed literals.
//! Put each directly returned literal in a private static in the defining
//! library. A downstream monomorphization can then refer to the symbol
//! even when its value changes. Rustc compiles both the initializer and
//! the uses and owns every decision to reuse a query or an object.
use rustc_ast::{ast::*, token};
use rustc_session::{config::OptLevel, Session};
use rustc_span::{sym, Ident, Symbol};
use rustc_structures::CrateType;

pub fn prepare(sess: &Session, krate: &mut Crate, trace: bool) {
    let opts = &sess.opts;
    // The matching Cargo patch changes both unit identity and -Cmetadata
    // for local library builds with no macro dependencies. A build script
    // can change the compiler's environment after Cargo has selected the
    // unit. Use only the tracked marker paired with Cargo's normal hash.
    let [marker, hash] = opts.cg.metadata.as_slice() else {
        return;
    };
    if marker != "skyforge_literal_data_v1"
        || hash.len() != 16
        || !hash.bytes().all(|b| b.is_ascii_hexdigit())
        || opts.test
        || opts.incremental.is_none()
        || opts.optimize == OptLevel::No
        || !matches!(opts.crate_types.as_slice(), [CrateType::Rlib])
        || opts.unstable_opts.codegen_backend.is_some()
        || !opts.edition.at_least_rust_2018()
        || opts.externs.get("core").is_some()
        || krate.attrs.iter().any(|a| {
            a.has_name(sym::no_core)
                || a.has_name(sym::no_implicit_prelude)
                || a.has_name(sym::cfg_attr)
        })
        || krate
            .items
            .iter()
            .any(|i| matches!(&i.kind, ItemKind::ExternCrate(_, id) if id.name == sym::core))
    {
        return;
    }
    let mut count = 0;
    for item in &mut krate.items {
        match &mut item.kind {
            ItemKind::Fn(f) => count += function(f),
            ItemKind::Impl(imp) if imp.of_trait.is_none() && matches!(imp.constness, Const::No) => {
                for method in &mut imp.items {
                    if let AssocItemKind::Fn(f) = &mut method.kind {
                        count += function(f);
                    }
                }
            }
            _ => {}
        }
    }
    if trace {
        eprintln!("skyforge: measurements returned_literals={count}");
    }
}

fn function(f: &mut Fn) -> usize {
    if f.sig.header.has_qualifiers()
        || f.contract.is_some()
        || !f
            .generics
            .params
            .iter()
            .any(|p| !matches!(p.kind, GenericParamKind::Lifetime))
    {
        return 0;
    }
    let FnRetTy::Ty(output) = &f.sig.decl.output else {
        return 0;
    };
    let TyKind::Ref(
        _,
        MutTy {
            ty,
            mutbl: Mutability::Not,
        },
    ) = &output.kind
    else {
        return 0;
    };
    let result = match &ty.kind {
        TyKind::Path(None, path) if *path == sym::str => Borrowed::Text,
        TyKind::Slice(element) if matches!(&element.kind, TyKind::Path(None, path) if *path == sym::u8) => {
            Borrowed::Bytes
        }
        _ => return 0,
    };
    f.body.as_deref_mut().map_or(0, |b| result.block(b, true))
}

#[derive(Clone, Copy)]
enum Borrowed {
    Text,
    Bytes,
}

impl Borrowed {
    fn block(self, body: &mut Block, tail: bool) -> usize {
        if !matches!(body.rules, BlockCheckMode::Default) {
            return 0;
        }
        let len = body.stmts.len();
        let mut count = 0;
        for (i, stmt) in body.stmts.iter_mut().enumerate() {
            match &mut stmt.kind {
                StmtKind::Expr(e) => count += self.branch(e, tail && i + 1 == len),
                StmtKind::Semi(e) => count += self.branch(e, false),
                _ => {}
            }
        }
        count
    }

    // Only follow direct returns, tail blocks and their branches. Do not
    // descend into closures, const contexts, attributes or macro invocations.
    fn branch(self, expr: &mut Expr, tail: bool) -> usize {
        if !expr.attrs.is_empty() || expr.span.from_expansion() {
            return 0;
        }
        match &mut expr.kind {
            ExprKind::Ret(Some(e)) => self.branch(e, true),
            ExprKind::If(_, yes, no) => {
                self.block(yes, tail) + no.as_deref_mut().map_or(0, |e| self.branch(e, tail))
            }
            ExprKind::Block(b, None) => self.block(b, tail),
            ExprKind::Match(_, arms, _) => arms
                .iter_mut()
                .filter(|arm| arm.attrs.is_empty())
                .filter_map(|arm| arm.body.as_deref_mut())
                .map(|e| self.branch(e, tail))
                .sum(),
            ExprKind::Lit(lit)
                if tail
                    && lit.suffix.is_none()
                    && matches!(
                        (self, lit.kind),
                        (Self::Text, token::LitKind::Str | token::LitKind::StrRaw(_))
                            | (
                                Self::Bytes,
                                token::LitKind::ByteStr | token::LitKind::ByteStrRaw(_)
                            )
                    ) =>
            {
                let literal = *lit;
                self.materialize(expr, literal);
                1
            }
            _ => 0,
        }
    }

    // Equivalent to the block { static VALUE: &::core::primitive::str =
    // <original>; VALUE } or its byte slice equivalent. Keep the span,
    // spelling and escapes. No generated files or source-map inputs.
    fn materialize(self, expr: &mut Expr, lit: token::Lit) {
        let id = DUMMY_NODE_ID;
        let span = expr.span;
        let ident = Ident::new(Symbol::intern("__SKYFORGE_TEXT"), span);
        let literal = Expr {
            id,
            kind: ExprKind::Lit(lit),
            span,
            attrs: Default::default(),
            tokens: expr.tokens.take(),
        };
        let primitive = match self {
            Self::Text => sym::str,
            Self::Bytes => sym::u8,
        };
        let path = Path {
            span,
            segments: std::iter::once(PathSegment::path_root(span))
                .chain(
                    [sym::core, sym::primitive, primitive]
                        .map(|name| PathSegment::from_ident(Ident::new(name, span))),
                )
                .collect(),
        };
        let ty = |kind| Box::new(Ty { id, kind, span });
        let primitive = ty(TyKind::Path(None, path));
        let borrowed = match self {
            Self::Text => primitive,
            Self::Bytes => ty(TyKind::Slice(primitive)),
        };
        let item = Item {
            attrs: Default::default(),
            id,
            span,
            vis: Visibility {
                kind: VisibilityKind::Inherited,
                span,
            },
            kind: ItemKind::Static(Box::new(StaticItem {
                ident,
                ty: ty(TyKind::Ref(
                    None,
                    MutTy {
                        ty: borrowed,
                        mutbl: Mutability::Not,
                    },
                )),
                safety: Safety::Default,
                mutability: Mutability::Not,
                expr: Some(Box::new(literal)),
                define_opaque: None,
                eii_impl: None,
            })),
            tokens: None,
        };
        let value = Expr {
            id,
            kind: ExprKind::Path(None, Path::from_ident(ident)),
            span,
            attrs: Default::default(),
            tokens: None,
        };
        let stmts = [
            Stmt {
                id,
                kind: StmtKind::Item(Box::new(item)),
                span,
            },
            Stmt {
                id,
                kind: StmtKind::Expr(Box::new(value)),
                span,
            },
        ];
        let block = Block {
            stmts: stmts.into_iter().collect(),
            id,
            rules: BlockCheckMode::Default,
            span,
        };
        expr.kind = ExprKind::Block(Box::new(block), None);
    }
}

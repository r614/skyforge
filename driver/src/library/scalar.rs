//! Move a small, non-generic integer operation out of generic callers.
//! The AST walk only suggests typed helpers. Rustc still checks, lints
//! and optimizes the original expression and its operands unmodified.
//! Only a matching pair of optimized integer instructions permits a call.
extern crate rustc_hir as hir;
use rustc_middle::{mir, queries, ty::TyCtxt};
use rustc_span::{def_id::LocalDefId, Span, Spanned};
use std::sync::OnceLock;

mod prepare;
pub(super) use prepare::{enabled, plain, prepare, LIMIT};

const TAG: &str = "__skyforge#scalar";
const FN: &str = "__skyforge_scalar";

type Original = for<'tcx> fn(TyCtxt<'tcx>, LocalDefId) -> &'tcx mir::Body<'tcx>;
static ORIGINAL: OnceLock<Original> = OnceLock::new();

pub(super) fn install(providers: &mut queries::Providers) {
    let f = providers.optimized_mir;
    if std::ptr::fn_addr_eq(*ORIGINAL.get_or_init(|| f), f) {
        providers.optimized_mir = optimized;
    }
}

// The only admissible helper body is one total integer operation
// on its two arguments, written straight to the return place. Match
// the actual instruction after all normal checks, never its spelling.
// Projected places, unchecked operations, overflow tuples, floats and
// overloaded calls all fall through.
#[derive(PartialEq)]
struct Operation<'tcx> {
    kind: mir::BinOp,
    ty: rustc_middle::ty::Ty<'tcx>,
}

impl<'tcx> Operation<'tcx> {
    fn read(
        body: &mir::Body<'tcx>,
        stmt: &mir::Statement<'tcx>,
    ) -> Option<(Self, [mir::Local; 3])> {
        let mir::StatementKind::Assign(pair) = &stmt.kind else {
            return None;
        };
        let (dst, mir::Rvalue::BinaryOp(op, args)) = &**pair else {
            return None;
        };
        use mir::BinOp::*;
        if !matches!(op, Add | Sub | Mul | BitXor | BitOr | BitAnd) {
            return None;
        }
        let left = args.0.place()?.as_local()?;
        let right = args.1.place()?.as_local()?;
        let out = dst.as_local()?;
        let ty = body.local_decls[out].ty;
        if !ty.is_integral() || body.local_decls[left].ty != ty || body.local_decls[right].ty != ty
        {
            return None;
        }
        Some((Self { kind: *op, ty }, [out, left, right]))
    }

    fn helper(body: &mir::Body<'tcx>) -> Option<Self> {
        if body.basic_blocks.len() != 1 || body.arg_count != 2 {
            return None;
        }
        let block = &body.basic_blocks[mir::START_BLOCK];
        let [stmt] = block.statements.as_slice() else {
            return None;
        };
        if !matches!(block.terminator().kind, mir::TerminatorKind::Return) {
            return None;
        }
        let (instruction, places) = Self::read(body, stmt)?;
        (places.map(|place| place.as_u32()) == [0, 1, 2]).then_some(instruction)
    }

    fn find(&self, body: &mir::Body<'tcx>, span: Span) -> Option<(mir::BasicBlock, usize)> {
        for (bb, block) in body.basic_blocks.iter_enumerated() {
            if block.is_cleanup {
                continue;
            }
            for (n, stmt) in block.statements.iter().enumerate() {
                // The optimized span may include the surrounding parentheses.
                // It only selects a site. Both typed operations must match.
                if stmt.source_info.span.contains(span)
                    && Self::read(body, stmt).is_some_and(|(instruction, _)| instruction == *self)
                {
                    return Some((bb, n));
                }
            }
        }
        None
    }
}

// The local marker cannot be spelled in Rust source. Its initializer
// keeps the nested item reachable to the normal HIR collector. All
// three nodes were inserted with the original expression's span.
fn helper(tcx: TyCtxt<'_>, stmt: &hir::Stmt<'_>) -> Option<LocalDefId> {
    let hir::StmtKind::Let(local) = stmt.kind else {
        return None;
    };
    let hir::PatKind::Binding(_, _, tag, None) = local.pat.kind else {
        return None;
    };
    if tag.name.as_str() != TAG {
        return None;
    }
    let hir::ExprKind::Block(wrapper, _) = local.init?.kind else {
        return None;
    };
    let [item] = wrapper.stmts else { return None };
    let hir::StmtKind::Item(def) = item.kind else {
        return None;
    };
    let leaf = def.owner_id.def_id;
    (item.span == stmt.span
        && local.span == stmt.span
        && matches!(tcx.def_kind(leaf), hir::def::DefKind::Fn)
        && tcx.item_name(leaf.to_def_id()).as_str() == FN
        && tcx.generics_of(leaf).count() == 0)
        .then_some(leaf)
}

fn optimized<'tcx>(tcx: TyCtxt<'tcx>, id: LocalDefId) -> &'tcx mir::Body<'tcx> {
    let body = ORIGINAL.get().unwrap()(tcx, id);
    if !matches!(
        tcx.def_kind(id),
        hir::def::DefKind::Fn | hir::def::DefKind::AssocFn
    ) {
        return body;
    }
    let Some(source) = tcx.hir_maybe_body_owned_by(id) else {
        return body;
    };
    let hir::ExprKind::Block(block, _) = source.value.kind else {
        return body;
    };
    let mut changes = Vec::new();
    for stmt in block.stmts {
        let Some(leaf) = helper(tcx, stmt) else { break };
        let Some(instruction) = Operation::helper(tcx.optimized_mir(leaf)) else {
            continue;
        };
        if let Some((bb, n)) = instruction.find(body, stmt.span) {
            changes.push((bb, n, leaf));
        }
    }
    if changes.is_empty() {
        return body;
    }
    changes.sort_unstable_by_key(|(b, n, _)| (*b, *n));
    changes.dedup_by_key(|(b, n, _)| (*b, *n));
    if std::env::var_os("SKYFORGE_TRACE").is_some() {
        eprintln!("skyforge: measurements factored={}", changes.len());
    }
    // Leave the upstream arena value intact. Split from back to front
    // so multiple operations in one block keep their original indices.
    // as_mut invalidates the cached CFG. Move the old terminator and
    // debug annotations to the continuation without changing scopes.
    let mut updated = body.clone();
    let blocks = updated.basic_blocks.as_mut();
    for (bb, n, leaf) in changes.into_iter().rev() {
        let block = &mut blocks[bb];
        let rest = block.statements.split_off(n + 1);
        let stmt = block.statements.pop().unwrap();
        let mir::StatementKind::Assign(pair) = stmt.kind else {
            unreachable!()
        };
        let (destination, mir::Rvalue::BinaryOp(_, values)) = *pair else {
            unreachable!()
        };
        let (a, b) = *values;
        let mut next = mir::BasicBlockData::new_stmts(rest, block.terminator.take(), false);
        next.after_last_stmt_debuginfos =
            std::mem::replace(&mut block.after_last_stmt_debuginfos, stmt.debuginfos);
        let index = blocks.push(next);
        let span = stmt.source_info.span;
        let func = mir::Operand::function_handle(tcx, leaf.to_def_id(), &[], span);
        blocks[bb].terminator = Some(mir::Terminator {
            source_info: stmt.source_info,
            attributes: Default::default(),
            kind: mir::TerminatorKind::Call {
                func,
                args: Box::new([a, b].map(|node| Spanned { node, span })),
                destination,
                target: Some(index),
                // helper() proved a single non-panicking primitive operation
                // and a return, with no calls, asserts or cleanup edges.
                unwind: mir::UnwindAction::Unreachable,
                call_source: mir::CallSource::Normal,
                fn_span: span,
            },
        });
    }
    tcx.arena.alloc(updated)
}

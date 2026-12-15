//! Skip the second name for pre-LTO bitcode only when the compiler has
//! already selected this product and will discard the new session.
use super::*;
use std::{
    cell::RefCell,
    collections::BTreeMap,
    fs::File,
    os::windows::fs::{MetadataExt, OpenOptionsExt},
};

const SUFFIX: &str = ".pre-lto.bc";
const MAX_UNITS: usize = 4096;
const READ: u32 = 1;
const WRITE: u32 = 2;
const BACKUP_SEMANTICS: u32 = 0x0200_0000;
const OPEN_REPARSE_POINT: u32 = 0x0020_0000;
const REPARSE_POINT: u32 = 0x400;

struct Slot {
    source: OnceLock<File>,
    selected: std::sync::atomic::AtomicBool,
}

struct Borrow {
    old: PathBuf,
    new: PathBuf,
    verify: bool,
    slots: BTreeMap<String, Slot>,
    _directory: File,
}

// Like the batch plan, one handoff per compiler invocation. Only the
// submitting thread can elide a link. The ThinLTO coordinator can run on
// a different thread. Neither takes a shared lock per module.
static CURRENT: Mutex<Option<Arc<Borrow>>> = Mutex::new(None);
thread_local! {
    static SUBMIT: RefCell<Option<Arc<Borrow>>> = const { RefCell::new(None) };
}

pub(super) struct Submission;

pub(super) fn begin(tcx: TyCtxt<'_>) -> Submission {
    let guard = Submission;
    if env::var("SKYFORGE_BORROW_BITCODE").as_deref() != Ok("1") {
        return guard;
    }
    let Some(incr) = tcx.incr_comp_session else {
        return guard;
    };
    let Some(old) = incr.old_session_directory.as_deref() else {
        return guard;
    };
    let new = &*incr.new_session_directory;
    let products = tcx.dep_graph.previous_work_products();
    if !stage::transient(new) || old == new || products.len() > MAX_UNITS {
        return guard;
    }
    // SerializedModule::from_file opens the name again on the coordinator
    // thread. Reject reparse points and network filesystems, and prevent
    // renaming the finalized directory while those names are in use.
    let Ok(directory) = File::options()
        .read(true)
        .share_mode(READ | WRITE)
        .custom_flags(BACKUP_SEMANTICS | OPEN_REPARSE_POINT)
        .open(old)
    else {
        return guard;
    };
    if !directory
        .metadata()
        .is_ok_and(|m| m.is_dir() && m.file_attributes() & REPARSE_POINT == 0)
        || !crate::views::local_ntfs(&directory)
    {
        return guard;
    }
    let names = products
        .items()
        .map(|(_, wp)| wp.cgu_name.as_str())
        .into_sorted_stable_ord();
    let mut slots = BTreeMap::new();
    for name in names {
        if name.is_empty()
            || !name
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-' | b'.'))
        {
            continue;
        }
        slots.insert(
            name.to_owned(),
            Slot {
                source: OnceLock::new(),
                selected: false.into(),
            },
        );
    }
    let plan = Arc::new(Borrow {
        old: old.to_owned(),
        new: new.to_owned(),
        verify: env::var("SKYFORGE_VERIFY_BITCODE").as_deref() == Ok("1"),
        slots,
        _directory: directory,
    });
    assert!(CURRENT.lock().unwrap().replace(plan.clone()).is_none());
    SUBMIT.with(|s| assert!(s.replace(Some(plan)).is_none()));
    guard
}

impl Drop for Submission {
    fn drop(&mut self) {
        SUBMIT.with(|s| s.take());
    }
}

pub(super) fn submit(from: &Path, to: &Path) -> bool {
    SUBMIT
        .with_borrow(|slot| {
            let plan = slot.as_ref()?;
            let leaf = from.file_name()?.to_str()?;
            let name = leaf.strip_suffix(SUFFIX)?;
            let item = plan.slots.get(name)?;
            if from != plan.old.join(leaf) || to != plan.new.join(leaf) {
                return None;
            }
            // rustc holds the old directory lock through codegen. Also deny
            // writes and renames to this exact ordinary file until the join.
            let file = phases::timed("bitcode_open", || {
                File::options()
                    .read(true)
                    .share_mode(READ)
                    .custom_flags(OPEN_REPARSE_POINT)
                    .open(from)
            })
            .ok()?;
            let meta = file.metadata().ok()?;
            if !meta.is_file() || meta.file_attributes() & REPARSE_POINT != 0 {
                return None;
            }
            assert!(
                item.source.set(file).is_ok(),
                "duplicate bitcode submission"
            );
            Some(())
        })
        .is_some()
}

pub(super) struct Selection(Option<Arc<Borrow>>);

impl Selection {
    pub(super) fn start(c: &CodegenContext) -> Self {
        let plan = CURRENT.lock().unwrap().clone();
        if let Some(p) = &plan {
            assert_eq!(
                c.old_incr_comp_session_dir.as_deref(),
                Some(p.old.as_path())
            );
            assert_eq!(
                c.new_incr_comp_session_dir.as_deref(),
                Some(p.new.as_path())
            );
            assert!(stage::transient(&p.new));
        }
        Self(plan)
    }

    pub(super) fn input(&self, wp: &WorkProduct, original: PathBuf) -> PathBuf {
        let Some(plan) = &self.0 else { return original };
        let Some(slot) = plan.slots.get(&wp.cgu_name) else {
            return original;
        };
        if slot.source.get().is_none() {
            return original;
        }
        let leaf = format!("{}{SUFFIX}", wp.cgu_name);
        assert_eq!(original, plan.new.join(&leaf));
        if plan.verify {
            assert_eq!(
                fs::symlink_metadata(&original).unwrap_err().kind(),
                io::ErrorKind::NotFound
            );
        }
        assert!(!slot.selected.swap(true, Ordering::Relaxed));
        plan.old.join(leaf)
    }
}

pub(super) fn finish(incr: Option<&IncrCompSession>) {
    let mut count = 0usize;
    if let Some(plan) = CURRENT.lock().unwrap().take() {
        assert!(incr.is_some_and(|s| *s.new_session_directory == *plan.new));
        assert!(stage::transient(&plan.new));
        for slot in plan.slots.values() {
            let used = slot.selected.load(Ordering::Relaxed);
            assert_eq!(slot.source.get().is_some(), used, "unmatched bitcode input");
            count += usize::from(used);
        }
    }
    if env::var("SKYFORGE_BORROW_BITCODE").as_deref() == Ok("1")
        && (env::var_os("SKYFORGE_TRACE").is_some()
            || env::var_os("SKYFORGE_SESSION_TRACE").is_some())
    {
        eprintln!("skyforge: measurements borrowed_bitcode={count}");
    }
}

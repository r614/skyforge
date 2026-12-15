//! Only the isolated build host may construct this adapter.
#![feature(rustc_private)]
#![forbid(unsafe_code)]

extern crate memmap2;
extern crate rustc_data_structures;

#[cfg(not(skyforge_query_view))]
compile_error!("use the staged query-view host");

#[inline(never)]
pub fn into_mmap(view: memmap2::Mmap) -> rustc_data_structures::memmap::Mmap {
    drop(view);
    panic!("query-view constructor was not installed")
}

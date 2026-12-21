//! Scoped Windows probe for the pinned rustc 1.100.1 sysroot reader.
#![feature(rustc_private)]
#![allow(dead_code)]
extern crate rustc_data_structures;
extern crate rustc_driver;
extern crate rustc_session;

mod reader {
    include!("../patches/rustc/sysroot_view.rs");

    pub fn check(path: &Path) {
        let dir = Arc::new(pin_parent(path).unwrap());
        let leaf = path.file_name().unwrap().to_str().unwrap();
        let expected = std::fs::read(path).unwrap();
        let (first, hit) = retained(path, leaf, dir.clone()).unwrap();
        assert!(!hit);
        assert_eq!(&first[..], &expected);
        for cached in [false, true, true, false] {
            let start = Instant::now();
            for _ in 0..100 {
                let bytes = if cached {
                    let (bytes, hit) = retained(path, leaf, dir.clone()).unwrap();
                    assert!(hit);
                    bytes
                } else {
                    let view = guarded(path, false, leaf, FILE_SHARE_READ.0, dir.clone()).unwrap();
                    slice_owned(view, |v| &v.data[..])
                };
                assert_eq!(bytes.len(), expected.len());
                std::hint::black_box(bytes[0]);
            }
            println!("retained={cached} 100 opens in {:?}", start.elapsed());
        }
    }
}

fn main() {
    reader::check(std::path::Path::new(&std::env::args_os().nth(1).unwrap()));
}

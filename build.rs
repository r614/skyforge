// Only registry packages carry Cargo's publication record. Never infer a
// release from the user's Git checkout or fetch anything while building.
fn main() {
    println!("cargo:rerun-if-changed=build.rs");
    let record = std::fs::read_to_string(".cargo_vcs_info.json").unwrap_or_default();
    let mut revision = "";
    if !record.contains("\"dirty\"") {
        for line in record.lines() {
            if let Some(value) = line.trim().strip_prefix("\"sha1\":") {
                let id = value.trim().trim_end_matches(',').trim_matches('"');
                if id.len() == 40 && id.bytes().all(|b| b.is_ascii_hexdigit()) {
                    revision = id;
                }
            }
        }
    }
    println!("cargo:rustc-env=SKYFORGE_RELEASE_REV={revision}");
}

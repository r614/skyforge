//! Shared by the prepared Cargo and rustc binaries. Include the full
//! option in the Cargo unit hash and the suffix in rustc's tracked inputs.
pub const DATA: &str = "metadata=skyforge_literal_data_v2";
pub const OUTLINE: &str = "metadata=skyforge_outline_v1";
pub const BOTH: &str = "metadata=skyforge_literal_data_v2_outline_v1";
pub const SCALAR: &str = "metadata=skyforge_scalar_v2";
pub const DATA_SCALAR: &str = "metadata=skyforge_literal_data_v2_scalar_v2";

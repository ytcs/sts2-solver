//! Exact clairvoyant solver (plan stage 1): priced objective, strict state key, brute-force reference.
pub mod brute;
pub mod key;
pub mod objective;

pub use brute::{solve, BruteCfg, Enum, Solution, Stats};
pub use key::key;
pub use objective::{End, Outcome, Price, Root};

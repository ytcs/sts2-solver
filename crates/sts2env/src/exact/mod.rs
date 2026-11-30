//! Exact clairvoyant solver (plan stage 1): priced objective, strict state key, brute-force reference.
pub mod blind;
pub mod brute;
pub mod finders;
pub mod key;
pub mod objective;
pub mod okey;

pub use brute::{solve, BruteCfg, Enum, Solution, Stats};
pub use key::key;
pub use objective::{End, Front, Outcome, Point, Price, Root};

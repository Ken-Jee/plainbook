//! Memory for the static Linux release. musl's own allocator is slow; mimalloc is faster but keeps freed memory
//! unless told not to. These settings make it hand memory back at once, so an idle app stays small.

use std::ffi::{c_int, c_long};

#[global_allocator]
static GLOBAL: mimalloc::MiMalloc = mimalloc::MiMalloc;

/// `mi_option_purge_delay` in mimalloc 3's `mimalloc.h`. The test below fails if an update moves it.
const PURGE_DELAY: c_int = 15;

unsafe extern "C" {
    fn mi_option_get(option: c_int) -> c_long;
    fn mi_option_set(option: c_int, value: c_long);
}

/// Call once, first thing in `main`.
pub fn settle() {
    // Huge pages keep 2 MB for a few bytes. The `no_thp` feature stops mimalloc asking for them; this covers
    // machines that hand them out unasked.
    unsafe { libc::prctl(libc::PR_SET_THP_DISABLE, 1, 0, 0, 0) };
    if std::env::var_os("MIMALLOC_PURGE_DELAY").is_none() {
        unsafe { mi_option_set(PURGE_DELAY, 0) };
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn resident_mb() -> usize {
        let pages: usize = std::fs::read_to_string("/proc/self/statm").unwrap().split(' ').nth(1).unwrap().parse().unwrap();
        pages * 4096 / (1024 * 1024)
    }

    #[test]
    fn freed_memory_goes_back_at_once() {
        assert_eq!(unsafe { mi_option_get(PURGE_DELAY) }, 1000, "not the purge delay any more");
        settle();
        assert_eq!(unsafe { mi_option_get(PURGE_DELAY) }, 0);
        let before = resident_mb();
        let rows: Vec<String> = (0..1_000_000).map(|n| format!("a made-up transaction, number {n:020}")).collect();
        let full = resident_mb();
        assert!(full > before + 60, "{before} MB, then {full} MB");
        // The web server frees an old snapshot on another thread than the one that made it.
        std::thread::spawn(move || drop(rows)).join().unwrap();
        let after = resident_mb();
        assert!(after < before + 20, "{before} MB before, {full} MB full, {after} MB after freeing");
    }
}

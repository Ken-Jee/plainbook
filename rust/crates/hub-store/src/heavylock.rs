use std::os::fd::AsRawFd;
use std::os::unix::fs::OpenOptionsExt;
use std::path::Path;

pub const LOCK: &str = "heavy.lock";

pub struct Held(std::fs::File);

impl Drop for Held {
    fn drop(&mut self) {
        unsafe { libc::flock(self.0.as_raw_fd(), libc::LOCK_UN) };
    }
}

pub fn hold(data_dir: &Path, blocking: bool) -> std::io::Result<Held> {
    hold_file(&data_dir.join(LOCK), blocking)
}

pub fn hold_file(path: &Path, blocking: bool) -> std::io::Result<Held> {
    lock_file(path, blocking, false)
}

pub fn shared_file(path: &Path, blocking: bool) -> std::io::Result<Held> {
    lock_file(path, blocking, true)
}

pub fn refuse_unfinished_restore(data_dir: &Path) -> std::io::Result<()> {
    for name in ["restore-journal.json", "restore-journal.json.pending"] {
        match std::fs::symlink_metadata(data_dir.join(name)) {
            Ok(_) => return Err(std::io::Error::other("unfinished restore: inspect and recover the complete generation before opening stores")),
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => {}
            Err(error) => return Err(error),
        }
    }
    Ok(())
}

pub fn running(data_dir: &Path) -> std::io::Result<Held> {
    refuse_unfinished_restore(data_dir)?;
    let held = shared_file(&data_dir.join("running.lock"), false)?;
    refuse_unfinished_restore(data_dir)?;
    Ok(held)
}

fn lock_file(path: &Path, blocking: bool, shared: bool) -> std::io::Result<Held> {
    let f = std::fs::OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .truncate(false)
        .mode(0o600)
        .open(path)?;
    let op = (if shared { libc::LOCK_SH } else { libc::LOCK_EX })
        | if blocking { 0 } else { libc::LOCK_NB };
    loop {
        if unsafe { libc::flock(f.as_raw_fd(), op) } == 0 {
            return Ok(Held(f));
        }
        let e = std::io::Error::last_os_error();
        if e.kind() != std::io::ErrorKind::Interrupted {
            return Err(e);
        }
    }
}

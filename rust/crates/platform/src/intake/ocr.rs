use super::catalog::{Result, error};
use std::{
    fs,
    io::Read,
    os::unix::{fs::PermissionsExt, process::CommandExt},
    path::{Path, PathBuf},
    process::{Command, Stdio},
    time::{Duration, Instant},
};

pub struct Backend {
    pub binary: String,
    pub timeout: Duration,
    pub max_output: usize,
}
impl Default for Backend {
    fn default() -> Self {
        Self {
            binary: "tesseract".into(),
            timeout: Duration::from_secs(30),
            max_output: 200 * 1024,
        }
    }
}
impl Backend {
    fn executable(&self) -> Option<PathBuf> {
        if std::env::var("MONEYHUB_OCR").ok().as_deref() != Some("1") {
            return None;
        }
        let paths = if self.binary.contains('/') {
            vec![PathBuf::from(&self.binary)]
        } else {
            std::env::split_paths(&std::env::var_os("PATH").unwrap_or_default())
                .map(|p| p.join(&self.binary))
                .collect()
        };
        paths.into_iter().find(|p| {
            fs::metadata(p).is_ok_and(|m| m.is_file() && m.permissions().mode() & 0o111 != 0)
        })
    }
    pub fn available(&self) -> bool {
        self.executable().is_some()
    }
    pub fn text(&self, source: &Path) -> Result<String> {
        let binary = self
            .executable()
            .ok_or_else(|| error("OcrError", "OCR is off"))?;
        let info = fs::symlink_metadata(source)
            .map_err(|_| error("OcrError", "OCR: the input is not a regular file"))?;
        if !info.is_file() {
            return Err(error("OcrError", "OCR: the input is not a regular file"));
        }
        let source = fs::canonicalize(source)
            .map_err(|_| error("OcrError", "OCR: the input is not a regular file"))?;
        let mut head = Vec::with_capacity(16);
        let _ = fs::File::open(&source).and_then(|f| f.take(16).read_to_end(&mut head));
        if !["png", "jpg", "heic"].iter().any(|ext| super::catalog::image_magic(ext, &head))
            && !head.starts_with(b"%PDF-")
        {
            return Err(error("OcrError", "OCR: the input is not a PNG, JPEG, HEIC or PDF file"));
        }
        let mut command = Command::new(binary);
        crate::child_env::restrict(&mut command, &["TESSDATA_PREFIX", "OMP_THREAD_LIMIT"]);
        command
            .arg(source)
            .arg("stdout")
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped());
        unsafe {
            command.pre_exec(|| {
                if libc::setpgid(0, 0) == 0 {
                    Ok(())
                } else {
                    Err(std::io::Error::last_os_error())
                }
            });
        }
        let mut child = command
            .spawn()
            .map_err(|e| error("OcrError", format!("OCR: tesseract failed: {e}")))?;
        let stdout = child.stdout.take().unwrap();
        let stderr = child.stderr.take().unwrap();
        let cap = self.max_output;
        fn drain(mut stream: impl Read, cap: usize) -> Vec<u8> {
            let mut kept = vec![];
            let mut bytes = [0; 8192];
            loop {
                match stream.read(&mut bytes) {
                    Ok(0) | Err(_) => break,
                    Ok(n) => {
                        let room = cap.saturating_sub(kept.len());
                        kept.extend_from_slice(&bytes[..n.min(room)]);
                    }
                }
            }
            kept
        }
        let output = std::thread::spawn(move || drain(stdout, cap));
        let errors = std::thread::spawn(move || drain(stderr, 16 * 1024));
        let start = Instant::now();
        let mut timed_out = false;
        let mut cancelled = false;
        let status = loop {
            match child.try_wait() {
                Ok(Some(status)) => break Some(status),
                Err(_) => {
                    unsafe {
                        libc::kill(-(child.id() as i32), libc::SIGKILL);
                    }
                    let _ = child.kill();
                    let _ = child.wait();
                    break None;
                }
                Ok(None) => {}
            }
            cancelled = crate::STOP.load(std::sync::atomic::Ordering::SeqCst) != 0;
            if start.elapsed() >= self.timeout || cancelled {
                timed_out = !cancelled;
                unsafe {
                    libc::kill(-(child.id() as i32), libc::SIGKILL);
                }
                let _ = child.kill();
                break child.wait().ok();
            }
            std::thread::sleep(Duration::from_millis(10));
        };
        let bytes = output.join().unwrap_or_default();
        let detail = String::from_utf8_lossy(&errors.join().unwrap_or_default())
            .trim()
            .chars()
            .take(240)
            .collect::<String>();
        if timed_out {
            return Err(error(
                "OcrTimeout",
                format!(
                    "OCR: tesseract timed out after {} seconds",
                    self.timeout.as_secs_f64()
                ),
            ));
        }
        if cancelled {
            return Err(error("OcrError", "OCR: interrupted"));
        }
        let status = status.ok_or_else(|| error("OcrError", "OCR: tesseract failed"))?;
        if !status.success() {
            return Err(error(
                "OcrError",
                format!(
                    "OCR: tesseract exited {}: {detail}",
                    status.code().unwrap_or(-1)
                ),
            ));
        }
        Ok(String::from_utf8_lossy(&bytes).into_owned())
    }
}

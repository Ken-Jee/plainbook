
use std::io::{Read, Write};
use std::os::unix::process::CommandExt;
use std::process::{Command, ExitStatus, Output, Stdio};
use std::sync::atomic::Ordering;
use std::sync::mpsc;
use std::time::{Duration, Instant};

pub enum Stop {
    Spawn(std::io::Error),
    Timeout,
    Term,
}

pub fn code(status: &ExitStatus) -> i32 {
    status.code().unwrap_or_else(|| -std::os::unix::process::ExitStatusExt::signal(status).unwrap_or(0))
}

pub fn run(cmd: &mut Command, stdin: Option<Vec<u8>>, limit: Duration, on_term: bool) -> Result<Output, Stop> {
    if on_term {
        cmd.process_group(0);
    }
    let mut child = cmd
        .stdin(if stdin.is_some() { Stdio::piped() } else { Stdio::null() })
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .map_err(Stop::Spawn)?;
    if let (Some(mut s), Some(data)) = (child.stdin.take(), stdin) {
        std::thread::spawn(move || s.write_all(&data));
    }
    let (tx, rx) = mpsc::channel::<(usize, Vec<u8>)>();
    for (i, r) in [child.stdout.take().map(|r| Box::new(r) as Box<dyn Read + Send>), child.stderr.take().map(|r| Box::new(r) as _)]
        .into_iter()
        .enumerate()
    {
        let tx = tx.clone();
        std::thread::spawn(move || {
            let mut buf = Vec::new();
            if let Some(mut r) = r {
                let _ = r.read_to_end(&mut buf);
            }
            let _ = tx.send((i, buf));
        });
    }
    let deadline = Instant::now() + limit;
    let mut pipes: [Option<Vec<u8>>; 2] = [None, None];
    let mut status = None;
    let stop = loop {
        while let Ok((i, buf)) = rx.try_recv() {
            pipes[i] = Some(buf);
        }
        if status.is_none() {
            status = child.try_wait().ok().flatten();
        }
        if let (Some(st), [Some(_), Some(_)]) = (status, &pipes) {
            break Ok(st);
        }
        if on_term && crate::TERM.load(Ordering::SeqCst) != 0 {
            break Err(Stop::Term);
        }
        if Instant::now() >= deadline {
            break Err(Stop::Timeout);
        }
        let _ = rx.recv_timeout(Duration::from_millis(10)).map(|(i, buf)| pipes[i] = Some(buf));
    };
    match stop {
        Ok(status) => {
            let [out, err] = pipes;
            Ok(Output { status, stdout: out.unwrap_or_default(), stderr: err.unwrap_or_default() })
        }
        Err(e) => {
            if on_term {
                unsafe { libc::killpg(child.id() as libc::pid_t, libc::SIGKILL) };
            }
            let _ = child.kill();
            let _ = child.wait();
            Err(e)
        }
    }
}

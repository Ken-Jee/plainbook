
use std::process::Command;
use std::time::{Duration, Instant};
use workers::proc::{Stop, run};

fn wrapper() -> Command {
    let mut c = Command::new("sh");
    c.args(["-c", "sleep 8; true"]);
    c
}

#[test]
fn timeout_does_not_wait_for_grandchildren() {
    for on_term in [false, true] {
        let t = Instant::now();
        assert!(matches!(run(&mut wrapper(), None, Duration::from_millis(1500), on_term), Err(Stop::Timeout)));
        assert!(t.elapsed() < Duration::from_secs(4), "on_term={on_term}: {:?}", t.elapsed());
    }
}

#[test]
fn exited_child_with_a_held_pipe_times_out_like_python() {
    let mut c = Command::new("sh");
    c.args(["-c", "sleep 8 & echo started"]);
    let t = Instant::now();
    assert!(matches!(run(&mut c, None, Duration::from_millis(1500), true), Err(Stop::Timeout)));
    assert!(t.elapsed() < Duration::from_secs(4), "{:?}", t.elapsed());
}

#[test]
fn output_and_code() {
    let mut c = Command::new("sh");
    c.args(["-c", "cat; echo err >&2; exit 3"]);
    let Ok(o) = run(&mut c, Some(b"in".to_vec()), Duration::from_secs(10), false) else { panic!("ran") };
    assert_eq!((o.stdout.as_slice(), o.stderr.as_slice(), workers::proc::code(&o.status)), (&b"in"[..], &b"err\n"[..], 3));
}

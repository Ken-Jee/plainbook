use crate::Result;
use money_core::Day;
use serde_json::{Value, json};
use std::{
    path::Path,
    time::{Instant, SystemTime, UNIX_EPOCH},
};
use views::py::Get;
pub struct JobError {
    pub kind: String,
    pub message: String,
}
impl From<String> for JobError {
    fn from(message: String) -> Self {
        Self {
            kind: "RuntimeError".into(),
            message,
        }
    }
}
pub(crate) fn epoch(value: &str) -> Option<f64> {
    let dt = views::dt::Dt::parse(value)?;
    let origin = views::dt::Dt::parse("1970-01-01T00:00:00+00:00")?;
    Some(dt.minus(&origin)? as f64 / 1_000_000.0)
}
fn stamp(seconds: f64) -> Result<String> {
    let seconds = seconds.floor() as i64;
    let day = Day::from_ordinal(
        i32::try_from(719163 + seconds.div_euclid(86400))
            .map_err(|_| "schedule clock out of range")?,
    )
    .map_err(|e| e.to_string())?;
    let second = seconds.rem_euclid(86400);
    Ok(format!(
        "{}T{:02}:{:02}:{:02}+00:00",
        day.iso(),
        second / 3600,
        second / 60 % 60,
        second % 60
    ))
}
pub fn due(name: &str, every: f64, state: &Value, now: f64) -> bool {
    let job = state.at("jobs").at(name);
    // A backup that failed must not wait for tomorrow. One that met a running sync or import tries again in a minute.
    let every = match (name, job.s("state")) {
        ("backup", "failed") if job.s("error").contains(views::status::BACKUP_BUSY) => every.min(60.0),
        ("backup", "failed") => every.min(3600.0),
        _ => every,
    };
    // A time further ahead than one wait was saved while the clock was wrong.
    job.at("at")
        .as_str()
        .and_then(epoch)
        // A time far in the future comes from a clock that was wrong. Waiting for it could take years.
        .is_none_or(|last| (now - last).abs() >= every)
}
pub fn run_due(
    jobs: &[(String, f64)],
    dir: &Path,
    state_file: &str,
    now: Option<f64>,
    dry_run: bool,
    mut run: impl FnMut(&str) -> std::result::Result<Value, JobError>,
) -> Result<Value> {
    std::fs::create_dir_all(dir).map_err(|e| e.to_string())?;
    let path = dir.join(state_file);
    let mut state = match std::fs::read(&path) {
        Ok(bytes) => serde_json::from_slice::<Value>(&bytes).ok(),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => None,
        Err(e) => return Err(e.to_string()),
    }
    .filter(|v| v.is_object() && v.at("jobs").is_object())
    .unwrap_or(json!({"jobs":{}}));
    let now = now.unwrap_or_else(|| {
        SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map_or(0.0, |d| d.as_secs_f64())
    });
    let mut output = json!({});
    for (name, every) in jobs {
        if !due(name, *every, &state, now) {
            output[name] = json!({"state":"wait"});
            continue;
        }
        if dry_run {
            output[name] = json!({"state":"due"});
            continue;
        }
        let at = json!(stamp(now)?);
        if name == "backup" && state.at("jobs").at(name).is_object() {
            // Saved before it runs: a worker that dies in the backup still tried it.
            state["jobs"][name]["started"] = at.clone();
            crate::link_job::write_json(&path, &state)?;
        }
        let started = Instant::now();
        let mut result = match run(name) {
            Ok(got) => {
                let mut result = json!({"state":"ok"});
                if let Some(got) = got.as_object() {
                    result.as_object_mut().unwrap().extend(got.clone());
                }
                result
            }
            Err(e) => {
                json!({"state":"failed","error":format!("{}: {}",e.kind,e.message.chars().take(140).collect::<String>())})
            }
        };
        result["seconds"] =
            json!((started.elapsed().as_secs_f64() * 1000.0).round_ties_even() / 1000.0);
        let ok = result.s("state") == "ok";
        // A time from the future was saved while the clock was wrong.
        let past = |v: &Value| v.as_str().and_then(epoch).filter(|t| *t <= now + 86400.0).map(|_| v.clone());
        let last = state.at("jobs").at(name);
        let ok_at = if ok { at.clone() } else { past(last.at("ok_at")).unwrap_or(Value::Null) };
        // The first of the tries that failed since the last good one.
        let since = if ok {
            Value::Null
        } else {
            past(last.at("since")).or_else(|| if last.s("state") == "failed" { past(last.at("at")) } else { None }).unwrap_or_else(|| at.clone())
        };
        state["jobs"][name] =
            json!({"at":at,"state":result.at("state"),"error":result.at("error"),"ok_at":ok_at,"since":since});
        crate::link_job::write_json(&path, &state)?;
        output[name] = result;
    }
    Ok(output)
}

#[test]
fn a_clock_that_was_ahead_does_not_stop_a_job() {
    let state = json!({"jobs":{"sync":{"at":"2099-01-01T00:00:00+00:00"}}});
    let ran = epoch("2099-01-01T00:00:00+00:00").unwrap();
    assert!(due("sync", 600.0, &state, ran - 86400.0));
    assert!(!due("sync", 600.0, &state, ran - 5.0) && !due("sync", 600.0, &state, ran + 599.0));
    assert!(due("sync", 600.0, &state, ran + 600.0));
}

#[test]
fn a_failed_backup_tries_again_within_the_hour() {
    let saved = |state: &str| json!({"jobs":{"backup":{"at":"2030-06-15T00:00:00+00:00","state":state},"sync":{"at":"2030-06-15T00:00:00+00:00","state":state}}});
    let ran = epoch("2030-06-15T00:00:00+00:00").unwrap();
    let failed = saved("failed");
    assert!(!due("backup", 86400.0, &failed, ran + 3599.0) && due("backup", 86400.0, &failed, ran + 3600.0));
    assert!(!due("backup", 86400.0, &saved("ok"), ran + 3600.0));
    assert!(!due("sync", 14400.0, &failed, ran + 3600.0), "a bank has a request limit");
    let busy = json!({"jobs":{"backup":{"at":"2030-06-15T00:00:00+00:00","state":"failed","error":format!("RuntimeError: {}", crate::backup::BUSY)}}});
    assert!(!due("backup", 86400.0, &busy, ran + 59.0) && due("backup", 86400.0, &busy, ran + 60.0), "a sync ends within minutes");
}

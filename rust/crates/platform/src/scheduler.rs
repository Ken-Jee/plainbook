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
    state
        .at("jobs")
        .at(name)
        .at("at")
        .as_str()
        .and_then(epoch)
        .is_none_or(|last| now - last >= every)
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
        state["jobs"][name] =
            json!({"at":stamp(now)?,"state":result.at("state"),"error":result.at("error")});
        crate::link_job::write_json(&path, &state)?;
        output[name] = result;
    }
    Ok(output)
}

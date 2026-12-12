use crate::{
    Result,
    bank::{Store, load_file},
    sources,
};
use serde_json::{Value, json};
use std::{
    collections::BTreeMap,
    path::{Path, PathBuf},
};
use views::py::Get;
fn env(name: &str) -> Option<String> {
    std::env::var(name).ok().filter(|s| !s.is_empty())
}
fn expanded(raw: &str) -> PathBuf {
    if let Some(tail) = raw.strip_prefix("~/") {
        hub_store::config::home().join(tail)
    } else {
        raw.into()
    }
}
pub(crate) fn preset(name: &str, headers: &[String]) -> Result<Value> {
    let presets: Value = serde_json::from_str(include_str!("presets.json")).expect("presets");
    let entry = presets
        .as_array()
        .unwrap()
        .iter()
        .find(|p| p.s("name") == name)
        .ok_or_else(|| format!("file: 'unknown preset {name}'"))?;
    let mut mapping = json!({"date_format":entry.at("date_format"),"outflow":if entry.s("sign")=="card"{"positive"}else{"negative"}});
    if let Some(fields) = entry.at("positional").at("fields").as_array() {
        mapping["positional"] = json!(fields);
        for key in ["date", "amount", "description", "debit", "credit"] {
            if fields.iter().any(|v| v.as_str() == Some(key)) {
                mapping[key] = json!(key);
            }
        }
        return Ok(mapping);
    }
    let layouts = entry
        .at("layouts")
        .as_array()
        .ok_or("file: missing preset layout")?;
    let normalized: Vec<_> = headers.iter().map(|s| s.trim().to_lowercase()).collect();
    let layout = layouts
        .iter()
        .find(|l| {
            l.at("headers").as_array().is_some_and(|h| {
                h.iter()
                    .filter_map(Value::as_str)
                    .map(|s| s.trim().to_lowercase())
                    .collect::<Vec<_>>()
                    == normalized
            })
        })
        .or_else(|| layouts.first())
        .ok_or("file: missing preset layout")?;
    let column = |name: &str| {
        headers
            .iter()
            .find(|h| h.trim().eq_ignore_ascii_case(name))
            .cloned()
            .unwrap_or_else(|| name.into())
    };
    for key in [
        "date",
        "description",
        "amount",
        "debit",
        "credit",
        "pending",
    ] {
        if let Some(name) = layout.at(key).as_str() {
            mapping[key] = json!(column(name));
        }
    }
    Ok(mapping)
}
pub struct Settings {
    pub path: PathBuf,
    pub format: String,
    pub mapping: Value,
    pub preset: Option<String>,
    pub account: String,
    pub institution: Option<String>,
    pub currency: String,
}
impl Settings {
    pub fn from_options(options: &BTreeMap<String, String>) -> Result<Self> {
        let option = |key: &str, name: &str| {
            options
                .get(key)
                .filter(|v| !v.is_empty())
                .cloned()
                .or_else(|| env(name))
        };
        let path = expanded(
            &option("path", "MONEYHUB_IMPORT_FILE")
                .ok_or("file: set MONEYHUB_IMPORT_FILE to a CSV, OFX or QFX statement")?,
        );
        let format = option("format", "MONEYHUB_IMPORT_FORMAT")
            .unwrap_or_else(|| {
                path.extension()
                    .and_then(|s| s.to_str())
                    .unwrap_or("")
                    .into()
            })
            .to_lowercase();
        if !["csv", "ofx", "qfx"].contains(&format.as_str()) {
            return Err("file: the import file has no csv, ofx or qfx format".into());
        }
        let mapping = option("map", "MONEYHUB_IMPORT_MAP")
            .map(|s| {
                serde_json::from_str::<Value>(&s)
                    .map_err(|_| "file: MONEYHUB_IMPORT_MAP is not JSON".to_string())
            })
            .transpose()?;
        if mapping.as_ref().is_some_and(|m| !m.is_object()) {
            return Err("file: MONEYHUB_IMPORT_MAP must be a JSON object".into());
        }
        let selected = option("preset", "MONEYHUB_IMPORT_PRESET");
        if selected.is_some() && mapping.is_some() {
            return Err("file: give a CSV preset or a map, not both".into());
        }
        if selected.is_some() && format != "csv" {
            return Err("file: a CSV preset needs a CSV statement".into());
        }
        if let Some(name) = &selected {
            preset(name, &[])?;
        }
        Ok(Self {
            path,
            format,
            mapping: mapping
                .unwrap_or(json!({"date":"date","amount":"amount","description":"description"})),
            preset: selected,
            account: option("account", "MONEYHUB_IMPORT_ACCOUNT")
                .unwrap_or_default(),
            institution: option("name", "MONEYHUB_IMPORT_NAME"),
            currency: option("currency", "MONEYHUB_IMPORT_CURRENCY").unwrap_or_default(),
        })
    }
    pub fn parse(&self) -> Result<Value> {
        let data = sources::read_statement(&self.path)?;
        let text = sources::decode(&data, &self.format);
        if self.format == "csv" {
            let mapping = if let Some(name) = &self.preset {
                let mut reader = csv::ReaderBuilder::new()
                    .flexible(true)
                    .from_reader(text.as_bytes());
                let headers = reader
                    .headers()
                    .map_err(|e| e.to_string())?
                    .iter()
                    .map(str::to_string)
                    .collect::<Vec<_>>();
                preset(name, &headers)?
            } else {
                self.mapping.clone()
            };
            sources::parse_csv(
                &text,
                &mapping,
                &self.account,
                &self.currency,
                json!(self.institution),
            )
        } else {
            sources::parse_ofx(
                &text,
                &self.account,
                &self.currency,
                json!(self.institution),
            )
        }
    }
    pub fn sync(&self, bank_path: &Path) -> Result<Value> {
        let got = self.parse()?;
        let store = Store::open(bank_path)?;
        let started = crate::now();
        let (mut counts, item) = load_file(&store, &got, got.s("currency"), self.institution.as_deref())?;
        if let Some(fields) = counts.as_object_mut() {
            fields.remove("new_account");
        }
        store.record_run(&item, &started, true, Some(&counts), None)?;
        Ok(counts)
    }
}

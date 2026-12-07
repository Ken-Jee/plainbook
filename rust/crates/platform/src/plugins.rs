use hub_store::config::Config;
use serde_json::{Value, json};
use std::{
    io::{BufRead, BufReader, Read, Write},
    process::{Child, ChildStdin, Command, Stdio},
    sync::mpsc::{Receiver, RecvTimeoutError},
    time::Duration,
};
use views::py::Get;
#[derive(Debug)]
pub struct Error {
    pub class: String,
    pub message: String,
}
impl std::fmt::Display for Error {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "{}: {}", self.class, self.message)
    }
}
fn error(message: impl Into<String>) -> Error {
    Error {
        class: "RuntimeError".into(),
        message: message.into(),
    }
}
const REPLY_LIMIT: u64 = 64 * 1024 * 1024;
/// How long the server waits for one plugin answer before it stops the host. Plugin commands run
/// from the command line are not limited.
pub const DEADLINE: Duration = Duration::from_secs(30);
/// Allowed through to the plugin host besides `child_env::BASE`: Python's own settings and the
/// app's non-secret settings, so a plugin can still run the read-only command line. Secrets (the
/// sign-in password or hash, PIN, agent, push and webhook keys, bank credentials) and every
/// `_FILE` form never reach plugin code.
pub const PLUGIN_ENV: &[&str] = &[
    "PYTHONPATH",
    "PYTHONDONTWRITEBYTECODE",
    "VIRTUAL_ENV",
    "MONEYHUB_DATA_DIR",
    "MONEYHUB_BANK_DB",
    "MONEYHUB_STATEMENTS",
    "MONEYHUB_NO_AUTH",
    "MONEYHUB_BIND",
    "MONEYHUB_PORT",
    "MONEYHUB_ORIGIN",
    "MONEYHUB_ORIGINS",
    "MONEYHUB_RP_ID",
    "MONEYHUB_TRUSTED_PROXY",
    "MONEYHUB_TRUSTED_PROXY_FROM",
    "MONEYHUB_BANK_SOURCE",
    "MONEYHUB_NOTIFIER",
    "MONEYHUB_PLUGINS",
    "MONEYHUB_RECEIPTS",
    "MONEYHUB_RECEIPTS_MIN_FREE_MB",
    "MONEYHUB_RECEIPT_GRAMMAR",
    "MONEYHUB_RECEIPT_PACKS",
    "MONEYHUB_INTAKE_MAX_MB",
    "MONEYHUB_AGENT_RATE",
    "MONEYHUB_AGENT_AUDIT_DAYS",
    "MONEYHUB_LINK_HELPER",
    "MONEYHUB_LOGOS",
    "MONEYHUB_OCR",
    "MONEYHUB_APP_URL",
    "MONEYHUB_LOG",
    "MONEYHUB_TODAY",
];
struct Process {
    child: Child,
    input: ChildStdin,
    lines: Receiver<Result<String, &'static str>>,
}
impl Drop for Process {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}
pub struct Host {
    process: Option<Process>,
    pub metadata: Value,
    /// Per-answer deadline for everything except plugin commands.
    pub deadline: Duration,
}

#[derive(Clone, Copy, Debug)]
pub enum RoutePermission {
    OwnerFinancialRead,
}

impl Host {
    pub fn route_permission(&self, name: &str) -> Option<RoutePermission> {
        if !self.contains("routes", name) { return None; }
        match self.metadata.at("route_permissions").at(name).as_str()? {
            "owner.financial.read" => Some(RoutePermission::OwnerFinancialRead),
            _ => None,
        }
    }
    pub fn start(cfg: &Config, reserved: &[&str]) -> Self {
        let empty = json!({"loaded":[],"commands":[],"routes":[],"parsers":[],"bill_templates":[],"errors":[]});
        let mut host = Self {
            process: None,
            metadata: json!({"describe":empty,"parser_meta":[],"bill_template_meta":[],"command_help":{}}),
            deadline: DEADLINE,
        };
        if cfg.plugins.trim().is_empty() {
            return host;
        }
        if !crate::child_env::bank_vars_present().is_empty() {
            host.metadata["describe"]["errors"] = json!([
                "plugin host: plugins are not loaded in a process that holds bank credentials"
            ]);
            return host;
        }
        let result = (|| -> Result<Value, Error> {
            let python =
                std::env::var_os("MONEYHUB_PLUGIN_PYTHON").unwrap_or_else(|| "python3".into());
            let mut command = Command::new(python);
            // -P: never import from the working folder; run from / so the data folder is not it.
            command.args(["-u", "-P", "-m", "moneyhub_oss.plugin_host"]).current_dir("/");
            crate::child_env::restrict(&mut command, PLUGIN_ENV);
            let mut child = command
                .stdin(Stdio::piped())
                .stdout(Stdio::piped())
                .stderr(Stdio::null())
                .spawn()
                .map_err(|_| error("the optional Python plugin host could not start"))?;
            let input = child
                .stdin
                .take()
                .ok_or_else(|| error("plugin host input unavailable"))?;
            let mut output = BufReader::new(
                child
                    .stdout
                    .take()
                    .ok_or_else(|| error("plugin host output unavailable"))?,
            );
            let (send, lines) = std::sync::mpsc::channel();
            std::thread::spawn(move || loop {
                let mut raw = String::new();
                let line = match output.by_ref().take(REPLY_LIMIT + 1).read_line(&mut raw) {
                    Ok(0) => Err("plugin host did not return a bounded response"),
                    Ok(n) if n as u64 > REPLY_LIMIT => Err("plugin host did not return a bounded response"),
                    Ok(_) => Ok(raw),
                    Err(_) => Err("plugin host output failed"),
                };
                let last = line.is_err();
                if send.send(line).is_err() || last {
                    break;
                }
            });
            host.process = Some(Process {
                child,
                input,
                lines,
            });
            host.call(&json!({"operation":"init","modules":cfg.plugins,"reserved":reserved,"config":{"data_dir":cfg.data_dir,"bank_db":cfg.money_db,"bind":cfg.bind,"port":cfg.port,"no_auth":cfg.no_auth,"bank_source":cfg.bank_source,"notifier":cfg.notifier,"plugins":cfg.plugins,"receipts":cfg.receipts,"agent_rate":cfg.agent_rate,"agent_audit_days":cfg.agent_audit_days,"intake_max_mb":cfg.intake_max_mb}}))
        })();
        match result {
            Ok(metadata) => host.metadata = metadata,
            Err(e) => {
                host.process = None;
                host.metadata["describe"]["errors"] = json!([format!("plugin host: {e}")]);
            }
        }
        host
    }
    pub fn describe(&self) -> Value {
        self.metadata.at("describe").clone()
    }
    pub fn contains(&self, kind: &str, name: &str) -> bool {
        self.metadata
            .at("describe")
            .at(kind)
            .as_array()
            .is_some_and(|v| v.iter().any(|s| s.as_str() == Some(name)))
    }
    pub fn route(
        &mut self,
        name: &str,
        data: &Value,
        taxonomy: &[views::db::Row],
        query: &Value,
    ) -> Result<Value, Error> {
        #[derive(serde::Serialize)]
        struct Request<'a> {
            operation: &'static str,
            name: &'a str,
            data: &'a Value,
            taxonomy: &'a [views::db::Row],
            query: &'a Value,
        }
        self.call(&Request {
            operation: "route",
            name,
            data,
            taxonomy,
            query,
        })
    }
    pub fn call<T: serde::Serialize>(&mut self, message: &T) -> Result<Value, Error> {
        let message = serde_json::to_value(message).map_err(|_| error("plugin host input failed"))?;
        let deadline = (message.at("operation").as_str() != Some("command")).then_some(self.deadline);
        let process = self
            .process
            .as_mut()
            .ok_or_else(|| error("the optional Python plugin host is unavailable"))?;
        let sent = serde_json::to_writer(&mut process.input, &message)
            .ok()
            .and_then(|_| process.input.write_all(b"\n").ok())
            .and_then(|_| process.input.flush().ok());
        if sent.is_none() {
            self.process = None;
            return Err(error("plugin host input failed"));
        }
        let line = match deadline {
            Some(limit) => process.lines.recv_timeout(limit).map_err(|e| match e {
                RecvTimeoutError::Timeout => "the plugin did not answer in time; the plugin host was stopped",
                RecvTimeoutError::Disconnected => "plugin host output failed",
            }),
            None => process.lines.recv().map_err(|_| "plugin host output failed"),
        }
        .and_then(|line| line);
        let raw = match line {
            Ok(raw) => raw,
            Err(message) => {
                self.process = None;
                return Err(error(message));
            }
        };
        let reply = serde_json::from_str::<Value>(&raw)
            .map_err(|_| error("plugin host returned invalid JSON"))?;
        if let Some(error) = reply.get("error") {
            return Err(Error {
                class: error.s("class").into(),
                message: error.s("message").into(),
            });
        }
        reply
            .get("ok")
            .cloned()
            .ok_or_else(|| error("plugin host returned no result"))
    }
}

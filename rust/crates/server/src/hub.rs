use hub_store::config::Config;
use hub_store::{hubdb, source};
use money_core::Day;
use rusqlite::Connection;
use serde_json::Value;
use std::cell::{Cell, RefCell};
use std::sync::Arc;
use views::{Ctx, Fail, View};

type Key = (i128, u64, u64, Day, i64);

pub struct AgentAudit {
    pub actor: crate::identity::AccessContext,
    pub token: i64,
    pub tool: String,
    pub kind: String,
    pub mode: String,
    pub recorded: Option<Value>,
}

pub struct Hub {
    pub plugins: platform::plugins::Host,
    pub agent_audit: RefCell<Option<AgentAudit>>,
    pub cfg: Config,
    pub vcfg: views::Config,
    pub hub: Connection,
    pub identity: crate::identity::Identity,
    pub money: source::Money,
    version: Cell<u64>,
    cache: RefCell<Option<(Key, Arc<View>)>>,
    _running: hub_store::heavylock::Held,
}

pub fn today() -> Result<Day, String> {
    if let Some(v) = std::env::var("MONEYHUB_TODAY")
        .ok()
        .filter(|v| !v.is_empty())
    {
        return Day::parse_iso(&v).map_err(|_| format!("Invalid isoformat string: {v:?}"));
    }
    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map_or(0, |d| d.as_secs() as i64);
    let mut tm = std::mem::MaybeUninit::<libc::tm>::zeroed();
    let tm = unsafe {
        libc::localtime_r(&now, tm.as_mut_ptr());
        tm.assume_init()
    };
    Day::from_ymd(tm.tm_year + 1900, (tm.tm_mon + 1) as u32, tm.tm_mday as u32)
        .map_err(|e| e.to_string())
}

pub fn today_fail() -> Result<Day, Fail> {
    today().map_err(|_| Fail::Crash("ValueError"))
}

fn crash(e: rebuild::Error) -> Fail {
    Fail::Crash(match e {
        rebuild::Error::Py(name) => name,
        rebuild::Error::Money(_) => "OverflowError",
        rebuild::Error::Store(e) => return e.into(),
        rebuild::Error::Contract(_) => "ValueError",
    })
}

/// Hold the data folder open for this program, after settling a restore that was stopped partway.
pub fn lease(cfg: &Config) -> Result<hub_store::heavylock::Held, String> {
    let explain = |error: std::io::Error| hubdb::explain(&cfg.data_dir, &error.to_string());
    hubdb::private_dir(&cfg.data_dir).map_err(explain)?;
    if let Some(note) = platform::backup::recover(&platform::backup::Paths::configured(cfg))
        .map_err(|error| hubdb::explain(&cfg.data_dir, &error))?
    {
        eprintln!("{note}");
    }
    hub_store::heavylock::running(&cfg.data_dir).map_err(explain)
}

impl Hub {
    pub fn open(cfg: Config) -> Result<Hub, String> {
        let running = lease(&cfg)?;
        let mut hub = platform::backup::open_hub(&cfg)?;
        let identity = crate::identity::Identity::prepare(&mut hub, &cfg)?;
        let e = |e: rusqlite::Error| e.to_string();
        {
            let _held = hub_store::heavylock::hold_file(&cfg.hub_db().with_extension("sqlite.lock"), true)
                .map_err(|e| e.to_string())?;
            hubdb::seed_taxonomy(&hub).map_err(e)?;
            hubdb::seed_starters(&hub).map_err(e)?;
            hub.execute(crate::writes::transaction::OLD, []).map_err(e)?;
        }

        let money = source::Money::open(&cfg.money_db).map_err(|error| hubdb::explain(&cfg.money_db, &error.to_string()))?;
        let plugins = platform::plugins::Host::start(&cfg, &[]);
        Ok(Hub {
            plugins,
            agent_audit: RefCell::new(None),
            vcfg: cfg.views(),
            cfg,
            hub,
            identity,
            money,
            version: Cell::new(0),
            cache: RefCell::new(None),
            _running: running,
        })
    }

    pub fn record_agent_audit(&self, rows: i64, reference: &str) -> Result<(), Fail> {
        let mut context = self.agent_audit.borrow_mut();
        if let Some(context) = context.as_mut() {
            context.recorded = Some(
                platform::agents::record_actor(
                    &self.hub,
                    Some(context.token),
                    &context.tool,
                    &context.kind,
                    &context.mode,
                    true,
                    rows,
                    Some(reference),
                    Some((&context.actor.actor_id, &context.actor.household_id)),
                )
                .map_err(|_| Fail::Crash("OperationalError"))?,
            );
        }
        Ok(())
    }

    pub fn bump(&self) {
        self.version.set(self.version.get() + 1);
    }

    pub fn refresh(&mut self) -> rusqlite::Result<()> {
        let ino = source::stamp(&self.cfg.money_db).1;
        if ino != 0 {
            self.money.follow(ino)
        } else {
            Ok(())
        }
    }

    pub fn data(&self) -> Result<Arc<View>, Fail> {
        let (mtime, ino) = source::stamp(&self.cfg.money_db);
        let today = today_fail()?;
        let key = || -> Result<Key, Fail> {
            let dv: i64 = self
                .hub
                .prepare_cached("PRAGMA data_version")?
                .query_row([], |r| r.get(0))?;
            Ok((mtime, ino, self.version.get(), today, dv))
        };
        let before = key()?;
        if let Some((k, v)) = &*self.cache.borrow()
            && *k == before
        {
            return Ok(v.clone());
        }
        *self.cache.borrow_mut() = None;
        let stores = rebuild::Stores {
            money: &self.money.conn,
            hub: &self.hub,
        };
        let d = rebuild::rebuild_shared(&stores, today, true).map_err(crash)?;
        let v = Arc::new(View::from_value(d, &self.hub).map_err(|_| Fail::Crash("ValueError"))?);
        // glibc only: musl (the static release build) and macOS have no malloc_trim.
        #[cfg(all(target_os = "linux", target_env = "gnu"))]
        unsafe { libc::malloc_trim(0) };
        *self.cache.borrow_mut() = Some((before, v.clone()));
        Ok(v)
    }

    pub fn ctx(&self, today: Day) -> Ctx<'_> {
        Ctx {
            src: self,
            hub: &self.hub,
            money: &self.money.conn,
            today,
            cfg: &self.vcfg,
        }
    }
}

impl views::Source for Hub {
    fn view(&self) -> Result<Arc<View>, Fail> {
        self.data()
    }
}

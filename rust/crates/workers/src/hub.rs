
use crate::PyErr;
use crate::app::{self, Cfg};
use money_core::Day;
use rusqlite::Connection;
use serde_json::Value;
use std::sync::Arc;
use views::{Ctx, Fail, Source, View};

pub struct Hub {
    pub cfg: Cfg,
    pub hub: Connection,
    pub money: Connection,
    vcfg: views::Config,
    view: Option<Arc<View>>,
}

struct Fixed(Arc<View>);

impl Source for Fixed {
    fn view(&self) -> Result<Arc<View>, Fail> {
        Ok(self.0.clone())
    }
}

pub fn today() -> Result<Day, PyErr> {
    match std::env::var("MONEYHUB_TODAY") {
        Ok(s) if !s.is_empty() => Day::parse_iso(&s).map_err(|_| PyErr("ValueError", format!("Invalid isoformat string: '{s}'"))),
        _ => Ok(crate::clock::Now::system().date()),
    }
}

impl Hub {
    pub fn open(cfg: Cfg) -> Result<Hub, PyErr> {
        app::check_private_dir(&cfg.data_dir)?;
        let hub = app::open_app(&cfg.hub_db())?;
        let money = app::open_ro(&cfg.money_db)?;
        let vcfg = cfg.views();
        Ok(Hub { cfg, hub, money, vcfg, view: None })
    }

    pub fn view(&mut self) -> Result<Arc<View>, PyErr> {
        if let Some(v) = &self.view {
            return Ok(v.clone());
        }
        let v = self.fresh_view()?;
        self.view = Some(v.clone());
        Ok(v)
    }

    pub fn fresh_view(&self) -> Result<Arc<View>, PyErr> {
        self.view_on(&self.money)
    }

    pub fn view_on(&self, money: &Connection) -> Result<Arc<View>, PyErr> {
        let stores = rebuild::Stores { money, hub: &self.hub };
        let data = rebuild::rebuild_shared(&stores, today()?, true)?;
        Ok(Arc::new(View::from_value(data, &self.hub).map_err(|e| PyErr("ValueError", e))?))
    }

    pub fn get(&mut self, path: &str) -> Result<Value, PyErr> {
        let src = Fixed(self.view()?);
        let ctx = Ctx { src: &src, hub: &self.hub, money: &self.money, today: today()?, cfg: &self.vcfg };
        let r = views::get(&ctx, path, &[]).ok_or_else(|| PyErr("KeyError", path.to_string()))?;
        if r.status != 200 {
            let body: Value = serde_json::from_slice(&r.body).unwrap_or_default();
            let class = if r.status == 500 { "Exception" } else { "ApiError" };
            return Err(PyErr(class, body.get("error").and_then(Value::as_str).unwrap_or("").to_string()));
        }
        serde_json::from_slice(&r.body).map_err(|e| PyErr("ValueError", e.to_string()))
    }
}

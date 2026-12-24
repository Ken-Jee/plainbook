use super::{Key, impact, open_items, snap};
use crate::hub::Hub;
use crate::writes::{Body, R, api};
use rebuild::taxonomy::Taxonomy;
use receipts::feedback::{Host, Inputs};
use receipts::matching::Bank;
use receipts::pyv::{Fail as RxFail, Obj};
use rusqlite::Connection;
use serde_json::Value;
use std::sync::Arc;
use views::py::Get;
use views::{Fail, View};

pub(super) fn from_rx(e: RxFail) -> Fail {
    match e {
        RxFail::Api(status, msg) => Fail::Api(status, msg, None),
        RxFail::Py(name) => Fail::Crash(name),
        RxFail::Sql(e) => Fail::from(e),
    }
}

fn to_rx(e: Fail) -> RxFail {
    match e {
        Fail::Api(status, msg, _) => RxFail::Api(status, msg),
        Fail::Crash(name) => RxFail::Py(name),
        Fail::Unavailable(_) => RxFail::Py("RuntimeError"),
    }
}

fn taxonomy_rows(conn: &Connection) -> R<Vec<Value>> {
    let rows = views::db::rows(conn, "SELECT * FROM taxonomy ORDER BY sort, label", [])?;
    Ok(rows.into_iter().map(Value::Object).collect())
}

pub(super) fn tax(conn: &Connection) -> R<receipts::tax::Tax> {
    Ok(receipts::tax::Tax::from_rows(&taxonomy_rows(conn)?))
}

pub(crate) fn bank_rows(conn: &Connection, money: &Connection, tax: &Taxonomy) -> Result<Vec<Value>, rebuild::Error> {
    let mut logo = Vec::new();
    for c in ["logo_url", "website"] {
        logo.push(if rebuild::store::has_col(money, "transactions", c)? { c.to_string() } else { format!("NULL AS {c}") });
    }
    let sql = format!(
        "SELECT transaction_id, account_id, date, authorized_date, -amount_cents AS amount_cents, currency, name, merchant_name, pending, \
         pending_transaction_id, category_primary, category_detailed, payment_channel, updated_at, {} FROM transactions \
         WHERE {} ORDER BY date DESC, transaction_id",
        logo.join(", "), rebuild::store::USABLE
    );
    let raw = rebuild::store::rows_then(money, &sql, [], &rebuild::engine::OVERLAY_KEYS)?;
    let merchants = keyed(rebuild::store::rows(conn, "SELECT * FROM merchants", [])?, "merchant_key");
    let overrides = keyed(rebuild::store::rows(conn, "SELECT * FROM txn_overrides", [])?, "transaction_id");
    let rules = rebuild::store::rows(conn, "SELECT * FROM rules ORDER BY id", [])?;
    Ok(rebuild::engine::apply_overlays(raw, &merchants, &overrides, &rules, tax, &Default::default()))
}

fn keyed(rows: Vec<Value>, k: &str) -> rebuild::py::FastIndexMap<String, Value> {
    rows.into_iter().map(|r| (rebuild::engine::value_str(r.at(k)), r)).collect()
}

fn bank(hub: &Hub) -> Result<Bank, rebuild::Error> {
    let conn = &hub.hub;
    let tax = Taxonomy::new(rebuild::store::rows(conn, "SELECT * FROM taxonomy ORDER BY sort, label", [])?);
    let txns = bank_rows(conn, &hub.money.conn, &tax)?;
    Ok(txns.into_iter().map(|t| (rebuild::engine::value_str(t.at("transaction_id")), t)).collect())
}

struct RxHost<'a> {
    hub: &'a Hub,
    access: &'a crate::permission::Access,
    d0: Arc<View>,
    entered: bool,
}

impl Host for RxHost<'_> {
    fn feedback_created(&mut self, conn: &Connection, id: i64) -> receipts::pyv::R<()> {
        super::attribute(conn, id, self.access).map_err(to_rx)
    }
    fn snap(&mut self, conn: &Connection, keys: &[Key]) -> receipts::pyv::R<Vec<Value>> {
        self.entered = true;
        snap(conn, keys).map_err(to_rx)
    }

    fn impact(&mut self, _conn: &Connection) -> receipts::pyv::R<Obj> {
        self.hub.bump();
        let d1 = self.hub.data().map_err(to_rx)?;
        impact(&self.d0, &d1, None).map(|i| i.obj()).map_err(to_rx)
    }
}

type Call = fn(&Connection, &mut dyn Host, &Obj, &Inputs) -> receipts::pyv::R<Value>;

fn run(hub: &mut Hub, body: &Body, call: Call, access: &crate::permission::Access) -> R<Value> {
    if !hub.vcfg.receipts {
        return api(404, "not found");
    }
    let d0 = hub.data()?;
    let open = open_items(hub)?;
    let tax = tax(&hub.hub)?;
    let bank = bank(hub).map_err(crate::writes::rb)?;
    let txns = rebuild::py::arr(d0.d.at("txns"));
    let inp = Inputs { tax: &tax, open: &open, txns, bank: &bank };
    let mut host = RxHost { hub, access, d0: d0.clone(), entered: false };
    let res = call(&hub.hub, &mut host, body, &inp);
    if host.entered {
        hub.bump();
    }
    let mut out = res.map_err(from_rx)?;
    let c = super::checks(hub)?;
    if let Some(o) = out.as_object_mut() {
        o.insert("remaining_checks".into(), c.at("count").clone());
        o.insert("progress".into(), c.at("progress").clone());
    }
    Ok(out)
}

pub(super) fn feedback_item(hub: &mut Hub, body: &Body, access: &crate::permission::Access) -> R<Value> {
    run(hub, body, receipts::feedback::feedback_item, access)
}

pub(super) fn feedback_receipt(hub: &mut Hub, body: &Body, access: &crate::permission::Access) -> R<Value> {
    run(hub, body, receipts::feedback::feedback_receipt, access)
}

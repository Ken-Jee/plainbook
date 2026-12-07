use crate::Result;
use money_core::Cents;
use receipts::{categorize, identity, matching, tax::Tax};
use rusqlite::Connection;
use serde_json::{Value, json};
use std::{collections::HashSet, path::Path};
use views::{db, py::Get};

struct Bank<'a>(&'a Path);
impl matching::BankSource for Bank<'_> {
    fn view(&mut self, conn: &Connection, _tax: &Tax) -> receipts::pyv::R<matching::Bank> {
        let bank = hub_store::source::connect_ro(self.0)?;
        let rows =
            rebuild::bank_view(&bank, conn).map_err(|_| receipts::pyv::Fail::Py("ValueError"))?;
        Ok(rows
            .into_iter()
            .map(|row| (row.s("transaction_id").to_string(), row))
            .collect())
    }
    fn ids(&mut self) -> receipts::pyv::R<HashSet<String>> {
        let bank = hub_store::source::connect_ro(self.0)?;
        let mut statement = bank.prepare("SELECT transaction_id FROM transactions")?;
        Ok(statement
            .query_map([], |row| row.get(0))?
            .collect::<std::result::Result<_, _>>()?)
    }
}
fn receipt_error(error: receipts::pyv::Fail) -> String {
    match error {
        receipts::pyv::Fail::Py(name) => name.into(),
        receipts::pyv::Fail::Api(_, message) => message,
        receipts::pyv::Fail::Sql(e) => e.to_string(),
    }
}
fn sql(conn: &Connection, statement: &str, values: &[Value]) -> Result<()> {
    conn.execute(
        statement,
        rusqlite::params_from_iter(values.iter().map(db::sql_value)),
    )
    .map_err(|e| e.to_string())?;
    Ok(())
}
pub fn load(conn: &Connection, bank: &Path, result: &Value, sha: &str) -> Result<i64> {
    let rows = result
        .at("rows")
        .as_array()
        .ok_or("orders: rows must be a list")?;
    let stamp = crate::now();
    let mut ids = vec![];
    conn.execute_batch("BEGIN IMMEDIATE")
        .map_err(|e| e.to_string())?;
    let write = (|| -> Result<()> {
        for order in rows {
            let mut items=order.at("items").as_array().into_iter().flatten().map(|item|json!({"raw_text":item.at("title"),"description":item.at("title"),"qty":item.at("qty"),"unit_cents":item.at("unit_cents"),"line_cents":item.at("total_cents"),"discount_cents":0,"tax_cents":0,"category":null,"cat_source":null,"confidence":"plain"})).collect::<Vec<_>>();
            let shipping = order.i("shipping_cents");
            if shipping != 0 {
                items.push(json!({"raw_text":"Shipping","description":"Shipping","qty":1,"unit_cents":shipping,"line_cents":shipping,"discount_cents":0,"tax_cents":0,"category":null,"cat_source":null,"confidence":"plain"}));
            }
            let (key, _) = identity::identity_key(
                order.at("merchant").as_str(),
                None,
                order.at("order_id").as_str(),
                order.at("date").as_str(),
                order.at("total_cents").as_i64().map(Cents),
                Some(items.len() as i64),
            );
            if let Some(key) = &key {
                if conn
                    .query_row(
                        "SELECT 1 FROM receipts WHERE identity_key=? LIMIT 1",
                        [key],
                        |_| Ok(()),
                    )
                    .is_ok()
                {
                    continue;
                }
            }
            let subtotal = items
                .iter()
                .try_fold(0i64, |sum, item| sum.checked_add(item.i("line_cents")))
                .ok_or("orders: subtotal overflow")?;
            let checks = json!({"intake":{"source":format!("order:{}",order.s("source")),"sha":sha,"currency":order.at("currency")}});
            sql(
                conn,
                "INSERT INTO receipts(created_at,updated_at,status,source,store,txn_number,purchased_at,subtotal_cents,tax_cents,total_cents,item_count,identity_key,decoded_at,engine,checks) VALUES(?,?,'decoded','order',?,?,?,?,?,?,?,?,?,'order',?)",
                &[
                    json!(stamp),
                    json!(stamp),
                    order.at("merchant").clone(),
                    order.at("order_id").clone(),
                    order.at("date").clone(),
                    json!(subtotal),
                    order.at("tax_cents").clone(),
                    order.at("total_cents").clone(),
                    json!(items.len()),
                    json!(key),
                    json!(stamp),
                    json!(views::json::dumps_spaced(&checks)),
                ],
            )?;
            let id = conn.last_insert_rowid();
            for (index, item) in items.iter().enumerate() {
                let mut values = vec![json!(id), json!(index + 1)];
                values.extend(
                    [
                        "raw_text",
                        "description",
                        "qty",
                        "unit_cents",
                        "line_cents",
                        "discount_cents",
                        "tax_cents",
                        "category",
                        "cat_source",
                        "confidence",
                    ]
                    .iter()
                    .map(|key| item.at(key).clone()),
                );
                sql(
                    conn,
                    "INSERT INTO receipt_items(receipt_id,line,raw_text,description,qty,unit_cents,line_cents,discount_cents,tax_cents,category,cat_source,confidence) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    &values,
                )?;
            }
            ids.push(id);
        }
        Ok(())
    })();
    if let Err(error) = write {
        let _ = conn.execute_batch("ROLLBACK");
        return Err(error);
    }
    conn.execute_batch("COMMIT").map_err(|e| e.to_string())?;
    let taxonomy = db::rows(conn, "SELECT * FROM taxonomy ORDER BY sort,label", [])
        .map_err(|e| e.to_string())?;
    let taxonomy = taxonomy.into_iter().map(Value::Object).collect::<Vec<_>>();
    let tax = Tax::from_rows(&taxonomy);
    let defaults = hub_store::source::connect_ro(bank)
        .ok()
        .and_then(|money| rebuild::bank_view(&money, conn).ok())
        .map(|txns| categorize::defaults_from_txns(&txns))
        .or_else(|| categorize::merchant_defaults(conn, &tax).ok());
    if let Some(defaults) = defaults {
        for id in &ids {
            if let Err(e) = categorize::after_decode(conn, *id, &tax, &defaults) {
                if !matches!(e, receipts::pyv::Fail::Sql(_)) {
                    return Err(receipt_error(e));
                }
            }
        }
    }
    for order in rows {
        let merchant = order.at("merchant").as_str();
        let key = rebuild::engine::merchant_key(merchant, merchant);
        matching::learn(conn, merchant, &key).map_err(receipt_error)?;
    }
    if !rows.is_empty() {
        if let Err(e) = matching::run_job(conn, &mut Bank(bank), &tax) {
            if !matches!(e, receipts::pyv::Fail::Sql(_)) {
                return Err(receipt_error(e));
            }
        }
    }
    Ok(ids.len() as i64)
}

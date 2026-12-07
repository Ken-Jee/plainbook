use super::{Error, Result, schema};
use crate::agents::canonical;
use hub_store::hubdb;
use rusqlite::{Connection, params};
use serde_json::{Value, json};
use views::py::Get;
fn default() -> Value {
    serde_json::from_str(include_str!("default-home.json")).expect("default layout")
}
fn load(text: &str) -> Result<Value> {
    let value =
        serde_json::from_str(text).map_err(|_| Error::from("the stored view is not valid JSON"))?;
    schema::layout(&value).map_err(|e| format!("the stored view is invalid: {}", e.message).into())
}
fn rows<P: rusqlite::Params>(conn: &Connection, sql: &str, args: P) -> Result<Vec<Value>> {
    Ok(views::db::rows(conn, sql, args)?
        .into_iter()
        .map(Value::Object)
        .collect())
}
fn tx<T>(conn: &Connection, f: impl FnOnce() -> Result<T>) -> Result<T> {
    let own = conn.is_autocommit();
    if own {
        conn.execute_batch("BEGIN IMMEDIATE")?;
    }
    let result = f();
    if own {
        conn.execute_batch(if result.is_ok() { "COMMIT" } else { "ROLLBACK" })?;
    }
    result
}
fn parents(conn: &Connection, id: &str) -> Result<Value> {
    Ok(hubdb::get_setting(conn, &format!("views.parents.{id}"))?
        .and_then(|s| serde_json::from_str::<Value>(&s).ok())
        .filter(Value::is_object)
        .unwrap_or(json!({})))
}
pub fn ensure_default(conn: &Connection) -> Result<()> {
    if conn
        .query_row("SELECT 1 FROM views WHERE id='home'", [], |r| {
            r.get::<_, i64>(0)
        })
        .is_err()
    {
        let stamp = crate::now();
        let text = canonical(&default());
        conn.execute("INSERT OR IGNORE INTO views(id,name,layout_json,revision,updated_at,updated_by) VALUES('home','Home',?,1,?,'system')",params![text,stamp])?;
        conn.execute("INSERT OR IGNORE INTO view_revisions(view_id,revision,layout_json,at,\"by\",token_id) VALUES('home',1,?,?,'system',NULL)",params![text,stamp])?;
    }
    Ok(())
}
pub fn get(conn: &Connection, id: &str) -> Result<Value> {
    ensure_default(conn)?;
    let Some(row) = rows(
        conn,
        "SELECT name,layout_json,revision,updated_at,updated_by FROM views WHERE id=?",
        [id],
    )?
    .into_iter()
    .next() else {
        return Err(Error {
            status: 404,
            message: format!("no view {id}"),
        });
    };
    Ok(
        json!({"id":id,"name":row.at("name"),"layout":load(row.s("layout_json"))?,"revision":row.at("revision"),"updated_at":row.at("updated_at"),"updated_by":row.at("updated_by")}),
    )
}
pub fn list(conn: &Connection) -> Result<Value> {
    ensure_default(conn)?;
    Ok(json!(rows(
        conn,
        "SELECT id,name,revision,updated_at,updated_by FROM views ORDER BY id",
        []
    )?))
}
pub fn revisions(conn: &Connection, id: &str) -> Result<Value> {
    ensure_default(conn)?;
    let mut items = rows(
        conn,
        "SELECT revision,layout_json,at,\"by\",token_id FROM view_revisions WHERE view_id=? ORDER BY revision",
        [id],
    )?;
    for row in &mut items {
        row["layout"] = load(row.s("layout_json"))?;
        row.as_object_mut().unwrap().remove("layout_json");
    }
    Ok(json!(items))
}
fn prune(conn: &Connection, id: &str, current: i64) -> Result<()> {
    let count: i64 = conn.query_row(
        "SELECT count(*) FROM view_revisions WHERE view_id=?",
        [id],
        |r| r.get(0),
    )?;
    if count <= 50 {
        return Ok(());
    }
    let protected = if id == "home" { 1 } else { current };
    let gone = rows(
        conn,
        "SELECT revision FROM view_revisions WHERE view_id=? AND revision NOT IN (?,?) ORDER BY revision LIMIT ?",
        params![id, current, protected, count - 50],
    )?;
    for row in gone {
        conn.execute(
            "DELETE FROM view_revisions WHERE view_id=? AND revision=?",
            params![id, row.i("revision")],
        )?;
    }
    Ok(())
}
pub fn save(
    conn: &Connection, id: &str, layout: &Value, name: Option<&str>, by: &str,
    token: Option<i64>, actor: (&str, &str), audit: impl FnOnce(i64) -> Result<()>,
) -> Result<Value> {
    let (actor_id, household) = actor;
    let id = schema::id(&json!(id))?;
    let clean = schema::layout(layout)?;
    let text = canonical(&clean);
    let name = name
        .map(|s| schema::title(&json!(s), "view name", 80))
        .transpose()?;
    if by.trim().is_empty() || by.chars().count() > 40 {
        return Err("by must be a short label".into());
    }
    ensure_default(conn)?;
    tx(conn, || {
        let row = rows(conn, "SELECT name,revision FROM views WHERE id=?", [&id])?
            .into_iter()
            .next();
        if row.is_none()
            && conn.query_row("SELECT count(*) FROM views", [], |r| r.get::<_, i64>(0))? >= 20
        {
            return Err(Error {
                status: 409,
                message: "a store holds at most 20 views".into(),
            });
        }
        let newest: i64 = conn.query_row(
            "SELECT COALESCE(max(revision),0) FROM view_revisions WHERE view_id=?",
            [&id],
            |r| r.get(0),
        )?;
        let parent = row.as_ref().map_or(0, |r| r.i("revision"));
        let revision = parent.max(newest) + 1;
        let name = name.unwrap_or_else(|| {
            row.as_ref().map_or_else(
                || clean["pages"][0].s("title").to_string(),
                |r| r.s("name").to_string(),
            )
        });
        let stamp = crate::now();
        conn.execute("INSERT INTO views(id,name,layout_json,revision,updated_at,updated_by,updated_actor_id,household_id) VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET name=excluded.name,layout_json=excluded.layout_json,revision=excluded.revision,updated_at=excluded.updated_at,updated_by=excluded.updated_by,updated_actor_id=excluded.updated_actor_id,household_id=excluded.household_id",params![id,name,text,revision,stamp,by,actor_id,household])?;
        conn.execute("INSERT INTO view_revisions(view_id,revision,layout_json,at,\"by\",token_id,actor_id,household_id) VALUES(?,?,?,?,?,?,?,?)",params![id,revision,text,stamp,by,token,actor_id,household])?;
        let mut parents = parents(conn, &id)?;
        parents[revision.to_string()] = json!(parent);
        hubdb::set_setting(conn, &format!("views.parents.{id}"), &canonical(&parents))?;
        prune(conn, &id, revision)?;
        audit(revision)?;
        Ok(
            json!({"id":id,"name":name,"layout":clean,"revision":revision,"updated_at":stamp,"updated_by":by}),
        )
    })
}
pub fn undo(conn: &Connection, id: &str, by: &str, actor: (&str, &str)) -> Result<Value> {
    let (actor_id, household) = actor;
    ensure_default(conn)?;
    let current = get(conn, id)?;
    let from = current.i("revision");
    let parent = parents(conn, id)?
        .at(&from.to_string())
        .as_i64()
        .unwrap_or((from - 1).max(0));
    let Some(previous) = rows(
        conn,
        "SELECT revision,layout_json FROM view_revisions WHERE view_id=? AND revision=?",
        params![id, parent],
    )?
    .into_iter()
    .next() else {
        return Err("this view has no earlier revision".into());
    };
    let clean = load(previous.s("layout_json"))?;
    let stamp = crate::now();
    tx(conn, || {
        conn.execute(
            "UPDATE views SET layout_json=?,revision=?,updated_at=?,updated_by=?,updated_actor_id=?,household_id=? WHERE id=?",
            params![canonical(&clean), parent, stamp, by, actor_id, household, id],
        )?;
        Ok(())
    })?;
    Ok(
        json!({"id":id,"name":current.at("name"),"layout":clean,"revision":parent,"updated_at":stamp,"updated_by":by,"undone_from":from}),
    )
}
pub fn reset(conn: &Connection, id: &str, by: &str, actor: (&str, &str)) -> Result<Value> {
    if id != "home" {
        return Err("only the home view has a built-in default".into());
    }
    save(conn, id, &default(), Some("Home"), by, None, actor, |_| Ok(()))
}

use indexmap::IndexMap;
use money_core::Day;
use rebuild::py;
use rusqlite::{Connection, OptionalExtension};
use serde_json::{Map, Value, json};
use std::io::Read;
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::path::{Path, PathBuf};

pub const SCHEMA_VERSIONS: [i64; 1] = [1];
pub const MAX_BYTES: u64 = 5 * 1024 * 1024;
pub const MIN_STORE_VERSION: i64 = 8;
const AMOUNT_RANGE: (i64, i64) = (-100_000_000, 1_000_000_000);
const MAX_INT_DIGITS: usize = 4300;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Refused(pub &'static str);

pub type Counts = Map<String, Value>;

pub type Also<'a> = &'a dyn Fn(&Connection) -> rusqlite::Result<()>;

pub(crate) type Parsed = (Vec<String>, Vec<(&'static str, String)>);

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Row {
    pub ref_hash: String,
    pub biller_key: String,
    pub label: String,
    pub amount_cents: Option<i64>,
    pub prior_paid_cents: Option<i64>,
    pub statement_date: String,
    pub due_date: Option<String>,
    pub period_end: Option<String>,
    pub detail: Option<String>,
}

pub fn read_file(path: &Path) -> Result<Option<Vec<u8>>, Refused> {
    let not_regular = Refused("not a regular file");
    let mut f = match std::fs::OpenOptions::new().read(true).custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK).open(path) {
        Ok(f) => f,
        Err(e) if matches!(e.raw_os_error(), Some(libc::ENOENT | libc::ENOTDIR)) => return Ok(None),
        Err(_) => return Err(not_regular),
    };
    let st = f.metadata().map_err(|_| not_regular.clone())?;
    if !st.file_type().is_file() {
        return Err(not_regular);
    }
    if st.mode() & 0o7777 != 0o600 {
        return Err(Refused("mode is not 0600"));
    }
    if st.uid() != unsafe { libc::getuid() } {
        return Err(Refused("not owned by this user"));
    }
    if st.size() > MAX_BYTES {
        return Err(Refused("over 5 MB"));
    }
    let mut data = Vec::new();
    (&mut f).take(MAX_BYTES + 1).read_to_end(&mut data).map_err(|_| not_regular)?;
    if data.len() as u64 > MAX_BYTES {
        return Err(Refused("over 5 MB"));
    }
    Ok(Some(data))
}

#[derive(Debug, Clone)]
enum J {
    Null,
    Bool(bool),
    Int(Option<i64>),
    Float,
    Str(Vec<u32>),
    Arr(Vec<J>),
    Obj(IndexMap<String, J>),
}

static NULL: J = J::Null;

impl Drop for J {
    fn drop(&mut self) {
        let mut stack = Vec::new();
        let take = |v: &mut J, stack: &mut Vec<J>| match v {
            J::Arr(a) => stack.append(a),
            J::Obj(m) => stack.extend(m.drain(..).map(|(_, x)| x)),
            _ => {}
        };
        take(self, &mut stack);
        while let Some(mut v) = stack.pop() {
            take(&mut v, &mut stack);
        }
    }
}

impl J {
    fn get(&self, k: &str) -> &J {
        match self {
            J::Obj(m) => m.get(k).unwrap_or(&NULL),
            _ => &NULL,
        }
    }
}

fn ws(b: &[u8], mut i: usize) -> usize {
    while i < b.len() && matches!(b[i], b' ' | b'\t' | b'\n' | b'\r') {
        i += 1;
    }
    i
}

fn hex4(b: &[u8], i: usize) -> Option<u32> {
    let t = b.get(i..i + 4)?;
    t.iter().try_fold(0u32, |a, &c| Some(a * 16 + (c as char).to_digit(16)?))
}

fn string(s: &str, mut i: usize) -> Option<(Vec<u32>, usize)> {
    let b = s.as_bytes();
    let mut out = Vec::new();
    loop {
        let c = s.get(i..)?.chars().next()?;
        i += c.len_utf8();
        match c {
            '"' => return Some((out, i)),
            '\\' => {
                let e = *b.get(i)?;
                i += 1;
                let v = match e {
                    b'"' => 0x22,
                    b'\\' => 0x5c,
                    b'/' => 0x2f,
                    b'b' => 8,
                    b'f' => 12,
                    b'n' => 10,
                    b'r' => 13,
                    b't' => 9,
                    b'u' => {
                        let mut u = hex4(b, i)?;
                        i += 4;
                        if (0xd800..0xdc00).contains(&u) && b.get(i..i + 2) == Some(b"\\u") {
                            let lo = hex4(b, i + 2)?;
                            if (0xdc00..0xe000).contains(&lo) {
                                u = 0x10000 + ((u - 0xd800) << 10) + (lo - 0xdc00);
                                i += 6;
                            }
                        }
                        u
                    }
                    _ => return None,
                };
                out.push(v);
            }
            c if (c as u32) < 0x20 => return None,
            c => out.push(c as u32),
        }
    }
}

fn key_lossy(cp: &[u32]) -> String {
    cp.iter().map(|&c| char::from_u32(c).unwrap_or('\u{fffd}')).collect()
}

fn number(b: &[u8], mut i: usize) -> Option<(J, usize)> {
    let start = i;
    let digit = |i: usize| b.get(i).is_some_and(u8::is_ascii_digit);
    if b.get(i) == Some(&b'-') {
        i += 1;
    }
    match b.get(i)? {
        b'1'..=b'9' => {
            while digit(i) {
                i += 1;
            }
        }
        b'0' => i += 1,
        _ => return None,
    }
    let mut float = false;
    if b.get(i) == Some(&b'.') && digit(i + 1) {
        i += 2;
        while digit(i) {
            i += 1;
        }
        float = true;
    }
    if matches!(b.get(i), Some(b'e' | b'E')) {
        let save = i;
        i += 1;
        if matches!(b.get(i), Some(b'+' | b'-')) {
            i += 1;
        }
        let ds = i;
        while digit(i) {
            i += 1;
        }
        if i == ds {
            i = save;
        } else {
            float = true;
        }
    }
    if float {
        return Some((J::Float, i));
    }
    let text = std::str::from_utf8(&b[start..i]).ok()?;
    if text.trim_start_matches('-').len() > MAX_INT_DIGITS {
        return None;
    }
    Some((J::Int(text.parse::<i64>().ok()), i))
}

enum Frame {
    Arr(Vec<J>),
    Obj(IndexMap<String, J>, String),
}

fn member_key(s: &str, i: usize) -> Option<(String, usize)> {
    let b = s.as_bytes();
    if b.get(i) != Some(&b'"') {
        return None;
    }
    let (k, i) = string(s, i + 1)?;
    let i = ws(b, i);
    if b.get(i) != Some(&b':') {
        return None;
    }
    Some((key_lossy(&k), ws(b, i + 1)))
}

fn loads(s: &str) -> Option<J> {
    let b = s.as_bytes();
    let mut i = ws(b, 0);
    let mut stack: Vec<Frame> = Vec::new();
    loop {
        let lit = |w: &str| b[i..].starts_with(w.as_bytes());
        let mut v = match *b.get(i)? {
            b'{' => {
                i = ws(b, i + 1);
                if b.get(i) == Some(&b'}') {
                    i += 1;
                    J::Obj(IndexMap::new())
                } else {
                    let (k, ni) = member_key(s, i)?;
                    i = ni;
                    stack.push(Frame::Obj(IndexMap::new(), k));
                    continue;
                }
            }
            b'[' => {
                i = ws(b, i + 1);
                if b.get(i) == Some(&b']') {
                    i += 1;
                    J::Arr(Vec::new())
                } else {
                    stack.push(Frame::Arr(Vec::new()));
                    continue;
                }
            }
            b'"' => {
                let (st, ni) = string(s, i + 1)?;
                i = ni;
                J::Str(st)
            }
            b'n' if lit("null") => {
                i += 4;
                J::Null
            }
            b't' if lit("true") => {
                i += 4;
                J::Bool(true)
            }
            b'f' if lit("false") => {
                i += 5;
                J::Bool(false)
            }
            b'N' if lit("NaN") => {
                i += 3;
                J::Float
            }
            b'I' if lit("Infinity") => {
                i += 8;
                J::Float
            }
            b'-' if lit("-Infinity") => {
                i += 9;
                J::Float
            }
            _ => {
                let (n, ni) = number(b, i)?;
                i = ni;
                n
            }
        };
        loop {
            i = ws(b, i);
            match stack.last_mut() {
                None => return (i == b.len()).then_some(v),
                Some(Frame::Arr(a)) => {
                    a.push(v);
                    match *b.get(i)? {
                        b',' => {
                            i = ws(b, i + 1);
                            break;
                        }
                        b']' => {
                            i += 1;
                            let Some(Frame::Arr(a)) = stack.pop() else { unreachable!() };
                            v = J::Arr(a);
                        }
                        _ => return None,
                    }
                }
                Some(Frame::Obj(m, k)) => {
                    m.insert(std::mem::take(k), v);
                    match *b.get(i)? {
                        b',' => {
                            let (k2, ni) = member_key(s, ws(b, i + 1))?;
                            *k = k2;
                            i = ni;
                            break;
                        }
                        b'}' => {
                            i += 1;
                            let Some(Frame::Obj(m, _)) = stack.pop() else { unreachable!() };
                            v = J::Obj(m);
                        }
                        _ => return None,
                    }
                }
            }
        }
    }
}

fn int_in(v: &J, lo: i64, hi: i64, nullable: bool) -> Option<Option<i64>> {
    match v {
        J::Null if nullable => Some(None),
        J::Int(Some(n)) if (lo..=hi).contains(n) => Some(Some(*n)),
        _ => None,
    }
}

fn text_of(v: &J) -> Option<&[u32]> {
    match v {
        J::Str(cp) => Some(cp),
        _ => None,
    }
}

fn is_digit_cp(c: u32) -> bool {
    char::from_u32(c).is_some_and(|c| py::decimal(c).is_some())
}

fn date_in(v: &J, nullable: bool) -> Option<Option<String>> {
    if matches!(v, J::Null) && nullable {
        return Some(None);
    }
    let cp = text_of(v)?;
    let shape = cp.len() == 10 && cp.iter().enumerate().all(|(i, &c)| if i == 4 || i == 7 { c == '-' as u32 } else { is_digit_cp(c) });
    if !shape {
        return None;
    }
    Day::parse_iso(&key_lossy(cp)).ok().map(|d| Some(d.iso()))
}

fn control(c: u32) -> bool {
    c < 32 || (0x7f..0xa0).contains(&c)
}

fn ascii_full(v: &J, max: usize, first: fn(u8) -> bool, rest: fn(u8) -> bool) -> Option<String> {
    let cp = text_of(v)?;
    let ok = !cp.is_empty()
        && cp.len() <= max
        && cp.iter().enumerate().all(|(i, &c)| c < 128 && if i == 0 { first(c as u8) } else { rest(c as u8) });
    ok.then(|| key_lossy(cp))
}

fn ref_ok(v: &J) -> Option<String> {
    let hex = |c: u8| c.is_ascii_digit() || (b'a'..=b'f').contains(&c);
    ascii_full(v, 32, hex, hex).filter(|s| s.len() == 32)
}

fn key_ok(v: &J) -> Option<String> {
    ascii_full(v, 64, |c| c.is_ascii_lowercase() || c.is_ascii_digit(), |c| {
        c.is_ascii_lowercase() || c.is_ascii_digit() || b"._+-".contains(&c)
    })
}

fn row(obj: &J) -> Option<Row> {
    let ref_hash = ref_ok(obj.get("ref_hash"))?;
    let biller_key = key_ok(obj.get("biller_key"))?;
    let raw = text_of(obj.get("label"))?;
    let mut words: Vec<&[u32]> = Vec::new();
    for w in raw.split(|&c| char::from_u32(c).is_some_and(py::isspace)) {
        if !w.is_empty() {
            words.push(w);
        }
    }
    let label: Vec<u32> = words.join(&(' ' as u32));
    if !(1..=60).contains(&label.len()) || label.iter().any(|&c| control(c)) || label.iter().any(|&c| char::from_u32(c).is_none()) {
        return None;
    }
    let amount_cents = int_in(obj.get("amount_cents"), AMOUNT_RANGE.0, AMOUNT_RANGE.1, true)?;
    if !matches!(obj.get("amount_known"), J::Bool(b) if *b == amount_cents.is_some()) {
        return None;
    }
    let prior_paid_cents = int_in(obj.get("prior_paid_cents"), 0, AMOUNT_RANGE.1, true)?;
    let statement_date = date_in(obj.get("statement_date"), false)?.unwrap_or_default();
    let due_date = date_in(obj.get("due_date"), true)?;
    let period_end = date_in(obj.get("period_end"), true)?;
    let detail = None;
    Some(Row { ref_hash, biller_key, label: key_lossy(&label), amount_cents, prior_paid_cents, statement_date, due_date, period_end, detail })
}

pub fn parse(data: &[u8]) -> Result<(Vec<Row>, usize, usize), Refused> {
    let (mut rows, mut lines, mut bad) = (Vec::new(), 0, 0);
    for raw in data.split(|&c| c == b'\n') {
        if raw.iter().all(|c| b" \t\n\r\x0b\x0c".contains(c)) {
            continue;
        }
        lines += 1;
        let Some(obj) = std::str::from_utf8(raw).ok().and_then(loads) else {
            bad += 1;
            continue;
        };
        if !matches!(obj.get("v"), J::Int(Some(v)) if SCHEMA_VERSIONS.contains(v)) {
            return Err(Refused("unknown schema version"));
        }
        match row(&obj) {
            Some(r) => rows.push(r),
            None => bad += 1,
        }
    }
    Ok((rows, lines, bad))
}

pub fn schema_version(conn: &Connection) -> rusqlite::Result<Option<i64>> {
    let has: Option<i64> = conn
        .query_row("SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'", [], |r| r.get(0))
        .optional()?;
    if has.is_none() {
        return Ok(None);
    }
    conn.query_row("SELECT max(version) FROM schema_migrations", [], |r| r.get(0))
}

pub fn open_store(path: &Path, readonly: bool) -> Result<Connection, String> {
    use rusqlite::OpenFlags;
    if let Some(data) = path.parent() {
        hub_store::heavylock::refuse_unfinished_restore(data).map_err(|error| error.to_string())?;
    }
    if !path.is_file() {
        return Err(format!(
            "Plainbook app store not found at {}: start the server or run `plainbook migrate` first",
            path.display()
        ));
    }
    let mode = if readonly { OpenFlags::SQLITE_OPEN_READ_ONLY } else { OpenFlags::SQLITE_OPEN_READ_WRITE };
    let conn = Connection::open_with_flags(path, mode | OpenFlags::SQLITE_OPEN_NO_MUTEX).map_err(|e| e.to_string())?;
    conn.busy_timeout(std::time::Duration::from_millis(5000)).map_err(|e| e.to_string())?;
    let have = schema_version(&conn).map_err(|e| e.to_string())?;
    if have.unwrap_or(0) < MIN_STORE_VERSION {
        return Err(format!(
            "Plainbook app store is at schema v{}, statements need v{MIN_STORE_VERSION}: run `plainbook migrate` (the deploy backs the store up first)",
            have.map_or("None".into(), |v| v.to_string())
        ));
    }
    Ok(conn)
}

fn counts(dry_run: bool) -> Counts {
    let v = json!({"file": "ok", "lines": 0, "imported": 0, "already": 0, "malformed": 0, "new_billers": 0, "dry_run": dry_run});
    let Value::Object(m) = v else { unreachable!() };
    m
}

fn refused(mut out: Counts, why: &Refused) -> Counts {
    out.insert("file".into(), "refused".into());
    out.insert("reason".into(), why.0.into());
    out
}

pub fn import_file(conn: &Connection, path: &Path, dry_run: bool) -> rusqlite::Result<Counts> {
    match read_file(path) {
        Err(e) => Ok(refused(counts(dry_run), &e)),
        Ok(None) => {
            let mut out = counts(dry_run);
            out.insert("file".into(), "missing".into());
            Ok(out)
        }
        Ok(Some(data)) => import_data(conn, &data, dry_run, None),
    }
}

fn texts(conn: &Connection, sql: &str) -> rusqlite::Result<std::collections::HashSet<String>> {
    let mut st = conn.prepare(sql)?;
    let rows = st.query_map([], |r| r.get::<_, rusqlite::types::Value>(0))?;
    let mut out = std::collections::HashSet::new();
    for v in rows {
        if let rusqlite::types::Value::Text(s) = v? {
            out.insert(s);
        }
    }
    Ok(out)
}

pub fn import_data(
    conn: &Connection,
    data: &[u8],
    dry_run: bool,
    also: Option<Also>,
) -> rusqlite::Result<Counts> {
    let mut out = counts(dry_run);
    let (rows, lines, malformed) = match parse(data) {
        Ok(p) => p,
        Err(e) => return Ok(refused(out, &e)),
    };
    out.insert("lines".into(), lines.into());
    out.insert("malformed".into(), malformed.into());
    let known = texts(conn, "SELECT ref_hash FROM bill_statements")?;
    let billers = texts(conn, "SELECT DISTINCT biller_key FROM bill_statements")?;
    let mut seen = std::collections::HashSet::new();
    let mut fresh = Vec::new();
    let mut already = 0;
    for r in &rows {
        if known.contains(&r.ref_hash) || !seen.insert(r.ref_hash.as_str()) {
            already += 1;
            continue;
        }
        fresh.push(r);
    }
    let new_billers: std::collections::HashSet<&str> =
        fresh.iter().map(|r| r.biller_key.as_str()).filter(|k| !billers.contains(*k)).collect();
    out.insert("imported".into(), fresh.len().into());
    out.insert("already".into(), already.into());
    out.insert("new_billers".into(), new_billers.len().into());
    if dry_run || (fresh.is_empty() && also.is_none()) {
        return Ok(out);
    }
    let stamp = crate::app::now();
    conn.execute_batch("BEGIN IMMEDIATE")?;
    let work = || -> rusqlite::Result<()> {
        let mut ins = conn.prepare(
            "INSERT OR IGNORE INTO bill_statements(biller_key, label, statement_date, period_end, amount_cents, due_date, \
             prior_paid_cents, ref_hash, imported_at) VALUES(?,?,?,?,?,?,?,?,?)",
        )?;
        for r in &fresh {
            ins.execute(rusqlite::params![
                r.biller_key,
                r.label,
                r.statement_date,
                r.period_end,
                r.amount_cents,
                r.due_date,
                r.prior_paid_cents,
                r.ref_hash,
                stamp
            ])?;
        }
        if let Some(f) = also {
            f(conn)?;
        }
        Ok(())
    };
    match work().and_then(|()| conn.execute_batch("COMMIT")) {
        Ok(()) => Ok(out),
        Err(e) => {
            let _ = conn.execute_batch("ROLLBACK");
            Err(e)
        }
    }
}

pub(crate) fn argparse(args: &[String], opts: &[(&'static str, bool)]) -> Result<Parsed, String> {
    let all: Vec<(&'static str, bool)> = opts.iter().copied().chain([("--help", false)]).collect();
    let negative = |a: &str| {
        let t = &a[1..];
        !t.is_empty() && (t.bytes().all(|c| c.is_ascii_digit()) || t.split_once('.').is_some_and(|(w, f)| {
            w.bytes().all(|c| c.is_ascii_digit()) && !f.is_empty() && f.bytes().all(|c| c.is_ascii_digit())
        }))
    };
    type Hit = Option<(&'static str, bool, Option<String>)>;
    let lookup = |a: &str| -> Result<Hit, String> {
        if a == "-h" {
            return Ok(Some(("--help", false, None)));
        }
        if !a.starts_with("--") {
            return Ok(None);
        }
        let (name, explicit) = match a.split_once('=') {
            Some((n, v)) => (n, Some(v.to_string())),
            None => (a, None),
        };
        if let Some(&(o, takes)) = all.iter().find(|(o, _)| *o == name) {
            return Ok(Some((o, takes, explicit)));
        }
        let hits: Vec<_> = all.iter().filter(|(o, _)| name.len() > 2 && o.starts_with(name)).collect();
        match hits.as_slice() {
            [] => Ok(None),
            [(o, takes)] => Ok(Some((o, *takes, explicit))),
            many => Err(format!(
                "ambiguous option: {name} could match {}",
                many.iter().map(|(o, _)| *o).collect::<Vec<_>>().join(", ")
            )),
        }
    };
    let optional = |a: &str| a.len() > 1 && a.starts_with('-') && !negative(a) && !a.contains(' ');
    let (mut pos, mut seen, mut unknown) = (Vec::new(), Vec::new(), Vec::new());
    let mut it = args.iter();
    let mut rest = false;
    while let Some(a) = it.next() {
        if rest || !a.starts_with('-') || a == "-" {
            pos.push(a.clone());
            continue;
        }
        if a == "--" {
            rest = true;
            continue;
        }
        match lookup(a)? {
            Some((o, false, Some(v))) => return Err(format!("argument {o}: ignored explicit argument '{v}'")),
            Some((o, false, None)) => seen.push((o, String::new())),
            Some((o, true, Some(v))) => seen.push((o, v)),
            Some((o, true, None)) => match it.next() {
                Some(v) if !(optional(v) || v == "--") => seen.push((o, v.clone())),
                _ => return Err(format!("argument {o}: expected one argument")),
            },
            None if optional(a) => unknown.push(a.clone()),
            None => pos.push(a.clone()),
        }
    }
    if seen.iter().any(|(o, _)| *o == "--help") {
        return Ok((pos, seen));
    }
    if !unknown.is_empty() {
        return Err(format!("unrecognized arguments: {}", unknown.join(" ")));
    }
    Ok((pos, seen))
}

pub fn cli(args: &[String]) -> i32 {
    const CMD: &str = "import-statements";
    let (pos, seen) = match argparse(args, &[("--dry-run", false)]) {
        Ok(p) => p,
        Err(e) => return crate::usage(CMD, &e),
    };
    if seen.iter().any(|(o, _)| *o == "--help") {
        println!("usage: plainbook {CMD} [-h] [--dry-run] [path]");
        return 0;
    }
    if pos.len() > 1 {
        return crate::usage(CMD, &format!("unrecognized arguments: {}", pos[1..].join(" ")));
    }
    let dry_run = !seen.is_empty();
    let fail = |e: String| {
        eprintln!("{e}");
        1
    };
    let cfg = match crate::app::Cfg::from_env() {
        Ok(c) => c,
        Err(e) => return fail(e),
    };
    if let Err(e) = crate::app::check_private_dir(&cfg.data_dir) {
        return fail(e);
    }
    let conn = match open_store(&cfg.hub_db(), dry_run) {
        Ok(c) => c,
        Err(e) => return fail(e),
    };
    let path = match pos.first() {
        Some(p) if !p.is_empty() => PathBuf::from(p),
        _ => cfg.statements.clone(),
    };
    match import_file(&conn, &path, dry_run) {
        Ok(r) => {
            println!("{CMD} {}", views::json::dumps_spaced(&Value::Object(r.clone())));
            if r["file"] == "refused" { 2 } else { 0 }
        }
        Err(e) => fail(e.to_string()),
    }
}

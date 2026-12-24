pub const MIGRATIONS: &[(i64, &str, &str)] = &[
    (1, "init", include_str!("migrations/001.sql")),
    (2, "p1_taxonomy_bills_sync", include_str!("migrations/002.sql")),
    (3, "p2_web_push", include_str!("migrations/003.sql")),
    (4, "connections", include_str!("migrations/004.sql")),
    (5, "ux_feedback", include_str!("migrations/005.sql")),
    (6, "receipts", include_str!("migrations/006.sql")),
    (7, "bill_statements", include_str!("migrations/007.sql")),
    (8, "folders", include_str!("migrations/008.sql")),
    (9, "keyed_subs_entries", include_str!("migrations/009.sql")),
    (10, "trials", include_str!("migrations/010.sql")),
    (11, "login_lockout", include_str!("migrations/011.sql")),
    (12, "agent_access", include_str!("migrations/012.sql")),
    (13, "views", include_str!("migrations/013.sql")),
    (14, "intake", include_str!("migrations/014.sql")),
    (15, "planner", include_str!("migrations/015.sql")),
    (16, "manual_debts", include_str!("migrations/016.sql")),
    (17, "manual_valuations", include_str!("migrations/017.sql")),
    (18, "account_classifications", include_str!("migrations/018.sql")),
    (19, "transaction_tags", include_str!("migrations/019.sql")),
    (20, "goal_schedule", include_str!("migrations/020.sql")),
    (21, "owner_identity", include_str!("migrations/021.sql")),
    (22, "operation_attribution", include_str!("migrations/022.sql")),
    (23, "budget_stops", include_str!("migrations/023.sql")),
    (24, "ids_used_once", include_str!("migrations/024.sql")),
];

#[test]
fn budget_history_upgrade_preserves_zero_and_fractional_limits() {
    let db = rusqlite::Connection::open_in_memory().unwrap();
    for &(_, _, sql) in &MIGRATIONS[..22] {
        db.execute_batch(sql).unwrap();
    }
    db.execute_batch("INSERT INTO budgets VALUES ('dining','2030-01',10000,1),
        ('dining','2030-03',12345,1), ('dining','2030-07',0,0)").unwrap();
    for &(_, _, sql) in &MIGRATIONS[22..] {
        db.execute_batch(sql).unwrap();
    }
    let mut stmt = db.prepare("SELECT month_from,amount_cents,rollover,removed FROM budget_versions ORDER BY month_from").unwrap();
    let versions: Vec<(String,i64,bool,bool)> = stmt.query_map([], |r| Ok((r.get(0)?,r.get(1)?,r.get(2)?,r.get(3)?)))
        .unwrap().collect::<Result<_,_>>().unwrap();
    assert_eq!(versions, [("2030-01".into(),10000,true,false), ("2030-03".into(),12345,true,false),
        ("2030-07".into(),0,false,false)]);
}

#[test]
fn a_deleted_ones_id_and_leftovers_do_not_reach_a_new_one() {
    let db = rusqlite::Connection::open_in_memory().unwrap();
    for &(_, _, sql) in &MIGRATIONS[..23] {
        db.execute_batch(sql).unwrap();
    }
    // Bill 2 has a deleted bill's id. Bill 3 was made while the clock was ahead. Bill 8 is gone.
    db.execute_batch(r#"INSERT INTO bills(id,label,created_at,updated_at,cancel_intent) VALUES
          (1,'Rent','2025-01-01','x',1), (2,'New','2025-03-01','x',0), (3,'Ahead','9999-01-01','x',0);
        INSERT INTO series_rules(series_key,field,scope,from_date,created_at) VALUES ('bill:1','skip','one','x','2025-02-01'),
          ('bill:2','skip','one','x','2025-02-01'), ('bill:2','amount','one','x','2025-04-01'),
          ('bill:3','skip','one','x','2025-02-01'), ('bill:8','skip','one','x','2025-02-01'), ('gym|out','skip','one','x','2025-02-01');
        INSERT INTO check_marks VALUES ('bill:1','later','2025-02-01'), ('bill:2','later','2025-02-01'), ('bill:9','later','2025-02-01'),
          ('merchant:x','later','2025-02-01');
        INSERT INTO rules(id,pattern,created_at) VALUES (1,'x','2025-03-01');
        INSERT INTO folder_members(folder_id,kind,ref,created_at) VALUES (1,'bill','1','2025-02-01'), (1,'bill','2','2025-02-01'),
          (1,'bill','8','2025-02-01'), (1,'rule','1','2025-02-01'), (1,'txn','t','2025-02-01');
        INSERT INTO feedback(created_at,target,target_id,action,before,payload) VALUES ('x','rule','12','create','[]',NULL),
          ('x','folder','nest','remove','cut off','cut off'), ('x','folder','nest','remove','[]','{"kind":"rule","ref":"14"}'),
          ('x','series','gym','is_bill','{"entries":[{"table":"bills","key":10,"rows":[]},{"table":"rules","key":99,"rows":[]}]}','{}');
        INSERT INTO goals(id,name,target_cents,created_at,contribution_cents) VALUES (3,'Trip',5,'x',7);
        INSERT INTO assets VALUES (5,'Car','Car',100,'2025-01-01');
        INSERT INTO debts VALUES (6,'Loan',100,'card','2025-01-01','Loan');"#).unwrap();
    let all = |table: &str| views::db::rows(&db, &format!("SELECT * FROM {table} ORDER BY id"), []).unwrap();
    let tables = ["bills", "goals", "rules", "assets", "debts"];
    let before = tables.map(all);
    db.execute_batch(MIGRATIONS[23].2).unwrap();
    assert_eq!(tables.map(all), before);
    let list = |sql: &str| -> String { db.query_row(sql, [], |r| r.get(0)).unwrap() };
    assert_eq!(list("SELECT group_concat(series_key||' '||field) FROM series_rules WHERE undone_at IS NULL"),
        "bill:1 skip,bill:2 amount,bill:3 skip,gym|out skip");
    assert_eq!(list("SELECT group_concat(key) FROM check_marks"), "bill:1,merchant:x");
    assert_eq!(list("SELECT group_concat(kind||ref) FROM folder_members"), "bill1,bill8,txnt");
    let next = |sql: &str| { db.execute(sql, []).unwrap(); db.last_insert_rowid() };
    assert_eq!(next("INSERT INTO bills(label,created_at,updated_at) VALUES('a','x','x')"), 11);
    assert_eq!(next("INSERT INTO rules(pattern,created_at) VALUES('a','x')"), 15);
    assert_eq!(next("INSERT INTO goals(name,target_cents,created_at) VALUES('a',1,'x')"), 4);
    db.execute_batch("DELETE FROM assets; DELETE FROM debts").unwrap();
    assert_eq!(next("INSERT INTO assets(name,category,balance_cents,balance_as_of) VALUES('a','b',1,'2025-01-01')"), 6);
    assert_eq!(next("INSERT INTO debts(name,balance_cents,linked_account_id,balance_as_of) VALUES('a',1,'card','2025-01-01')"), 7);
    assert!(db.execute("INSERT INTO debts(name,balance_cents,linked_account_id,balance_as_of) VALUES('b',1,'card','2025-01-01')", []).is_err());
}

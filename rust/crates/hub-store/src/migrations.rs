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

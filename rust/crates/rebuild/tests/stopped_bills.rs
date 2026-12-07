use money_core::Day;
use rebuild::{bills, py::FastIndexMap};
use serde_json::json;

#[test]
fn stopped_and_missing_public_bill_series_remain_unconfirmed_estimates() {
    let merchants = FastIndexMap::default();
    let stopped = json!({"series_key":"synthetic", "merchant_key":"synthetic", "merchant":"Synthetic bill",
        "kind":"bill", "active":false, "category":"utilities", "last_seen":"2030-05-18",
        "due_day":24, "typical_cents":8500});
    for series in [vec![stopped], vec![]] {
        let row = json!({"id":9, "label":"Synthetic bill", "series_key":"synthetic", "due_day":24,
            "amount_cents":8500, "active":1, "match_key":null, "cadence":null});
        let mut result = bills::reconcile_bills(&[row], &series, &merchants).unwrap();
        let before = result.bills[0].clone();
        assert_eq!(before["matched"], false);
        assert_eq!(before["estimate"], true);
        assert!(before.get("lapsed").is_none());
        assert!(before["match_key"].is_null());
        bills::apply_keyed(&mut result, &mut series.clone(), &[], &merchants, Day::parse_iso("2030-07-13").unwrap()).unwrap();
        assert_eq!(result.bills[0], before);
    }
}

use receipts::pure::call;
use serde_json::json;

#[test]
fn item_fields_survive_the_receipt_protocol() {
    for (template, lines, expected) in [
        (
            "walmart",
            vec!["MILK 012345678905 F 4.25 T", "SOAP 1012345678905 2.50 T"],
            json!([{"desc":"MILK","raw":"MILK 012345678905 F 4.25 T","price":425,"upc":"012345678905","flag":"T","fs":true},
                {"desc":"SOAP","upc_alt":"012345678905","price":250}]),
        ),
        (
            "target",
            vec!["123456789 SOAP T 4.25"],
            json!([{"code":"123456789","flag":"T","desc":"SOAP","price":425}]),
        ),
        (
            "costco",
            vec!["E 12345 RICE 4.25 T"],
            json!([{"code":"12345","flag":"T","fs":true,"desc":"RICE","price":425}]),
        ),
        (
            "samplemart",
            vec!["----------------", "RICE 4.25 T F", "ORDER TOTAL 4.25"],
            json!([{"flag":"T","fs":true,"desc":"RICE","price":425}]),
        ),
        (
            "generic",
            vec![
                "BEAN CAFE",
                "----------------",
                "COFFEE 4.25 T",
                "SUBTOTAL 4.25",
                "TOTAL 4.25",
            ],
            json!([{"flag":"T","desc":"COFFEE","price":425}]),
        ),
    ] {
        let result = call(
            "receipts.parse",
            &[json!("ocr"), json!(lines), json!(template)],
        )
        .unwrap();
        assert_eq!(
            result["items"].as_array().unwrap().len(),
            expected.as_array().unwrap().len(),
            "{template}"
        );
        for (item, fields) in result["items"]
            .as_array()
            .unwrap()
            .iter()
            .zip(expected.as_array().unwrap())
        {
            for (field, value) in fields.as_object().unwrap() {
                assert_eq!(&item[field], value, "{template}.{field}");
            }
        }
    }
}

#[test]
fn price_boundaries_preserve_refusals_and_spans() {
    for (text, expected) in [
        ("COFFEE 4.25 SKU 1,234", json!([425, 7, 11])),
        ("FEE O,99 TOTAL 1,2", json!([null, -1, -1])),
        ("FEE O,99", json!([99, 4, 8])),
    ] {
        assert_eq!(
            call("receipts.last_price", &[json!(text), json!(true)]).unwrap(),
            expected,
            "{text}"
        );
    }
}

#![allow(clippy::all)]
use crate::{Absent, Map};
use serde::{Deserialize, Serialize};
use serde_json::{Value};

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct HubDataTxnsItem {
    pub transaction_id: String,
    pub account_id: String,
    pub date: String,
    pub authorized_date: String,
    pub amount_cents: i64,
    pub currency: String,
    pub name: String,
    pub merchant_name: Option<String>,
    pub pending: i64,
    pub pending_transaction_id: Option<Value>,
    pub category_primary: String,
    pub category_detailed: String,
    pub payment_channel: String,
    pub updated_at: String,
    pub logo_url: Option<Value>,
    pub website: Option<Value>,
    pub merchant: String,
    pub merchant_key: String,
    pub category: String,
    pub category_source: String,
    pub note: Option<Value>,
    pub confirmed: bool,
    pub role: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct HubDataAccountsItem {
    pub account_id: String,
    pub item_id: String,
    pub institution_id: String,
    pub name: String,
    pub official_name: String,
    pub r#type: String,
    pub subtype: String,
    pub updated_at: String,
    pub mask: Option<Value>,
    pub current_cents: i64,
    pub available_cents: i64,
    pub limit_cents: Option<i64>,
    pub currency: String,
    pub fetched_at: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct HubDataRecurringItem {
    pub series_key: String,
    pub merchant: String,
    pub merchant_key: String,
    pub category: String,
    pub role: String,
    pub kind: String,
    pub cadence: String,
    pub typical_cents: i64,
    pub variable: bool,
    pub first_seen: String,
    pub last_seen: String,
    pub next_expected: Option<String>,
    pub late: bool,
    pub occurrences: i64,
    pub active: bool,
    pub account_id: String,
    pub yearly_cents: i64,
    pub price_change: Option<Value>,
    pub due_day: Option<i64>,
    pub weekday: Option<i64>,
    pub band: bool,
    pub status: Option<Value>,
    pub note: Option<Value>,
    pub cancelled_at: Option<Value>,
    pub charged_after_cancel: bool,
    pub counted: bool,
    #[serde(default, skip_serializing_if = "Absent::absent")]
    pub next_cents: Absent<Option<i64>>,
    #[serde(default, skip_serializing_if = "Absent::absent")]
    pub next_orig_date: Absent<Option<String>>,
    #[serde(default, skip_serializing_if = "Absent::absent")]
    pub uncertain: Absent<Vec<String>>,
    #[serde(default, skip_serializing_if = "Absent::absent")]
    pub projected: Absent<bool>,
    #[serde(default, skip_serializing_if = "Absent::absent")]
    pub rules: Absent<Vec<Value>>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct HubDataTaxItem {
    pub id: String,
    pub parent_id: Option<String>,
    pub label: String,
    pub role: String,
    pub own_role: Option<String>,
    pub depth: i64,
    pub path: String,
    pub archived: bool,
    pub sort: i64,
    pub bucket: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct HubDataMerchantsValue {
    pub merchant_key: String,
    pub label: Option<Value>,
    pub category: String,
    pub updated_at: String,
    pub confidence: f64,
    pub source: String,
    pub what: String,
    pub reason: String,
    pub confirmed: i64,
    pub kind: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct HubDataSync {
    pub institution: String,
    pub last_sync_at: String,
    pub last_sync_ok: bool,
    pub last_ok_at: String,
    pub error_code: Option<Value>,
    pub transactions: i64,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct HubDataBillsUnlistedSeriesItem {
    pub series_key: String,
    pub merchant: String,
    pub merchant_key: String,
    pub category: String,
    pub role: String,
    pub kind: String,
    pub cadence: String,
    pub typical_cents: i64,
    pub variable: bool,
    pub first_seen: String,
    pub last_seen: String,
    pub next_expected: Option<String>,
    pub late: bool,
    pub occurrences: i64,
    pub active: bool,
    pub account_id: String,
    pub yearly_cents: i64,
    pub price_change: Option<Value>,
    pub due_day: i64,
    pub weekday: Option<Value>,
    pub band: bool,
    pub status: Option<Value>,
    pub note: Option<Value>,
    pub cancelled_at: Option<Value>,
    pub charged_after_cancel: bool,
    pub counted: bool,
    pub next_cents: Option<i64>,
    pub next_orig_date: Option<String>,
    pub uncertain: Vec<String>,
    pub projected: bool,
    pub rules: Vec<Value>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct HubDataBills {
    pub bills: Vec<Value>,
    pub unlisted_series: Vec<HubDataBillsUnlistedSeriesItem>,
    pub unmatched_bills: Vec<Value>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct HubDataPaydays {
    pub source: Option<String>,
    pub cadence: Option<String>,
    pub next: Option<String>,
    pub confirmed: bool,
    pub basis: String,
    #[serde(default, skip_serializing_if = "Absent::absent")]
    pub weekday: Absent<i64>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct HubDataSafeBillsItem {
    pub merchant: String,
    pub date: String,
    pub amount_cents: Option<i64>,
    pub bill_cents: Option<i64>,
    pub covered_cents: i64,
    pub late: bool,
    pub estimate: bool,
    pub basis: String,
    pub orig_date: String,
    pub rules: Vec<Value>,
    #[serde(default, skip_serializing_if = "Absent::absent")]
    pub series_key: Absent<String>,
    #[serde(default, skip_serializing_if = "Absent::absent")]
    pub bill_id: Absent<i64>,
    #[serde(default, skip_serializing_if = "Absent::absent")]
    pub keyed: Absent<bool>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct HubDataSafe {
    pub safe_cents: Option<i64>,
    pub available_cents: i64,
    pub bills_cents: i64,
    pub bills_count: i64,
    pub estimates: i64,
    pub until: String,
    pub payday_known: bool,
    pub payday_source: Option<String>,
    pub bills: Vec<HubDataSafeBillsItem>,
    pub basis: String,
    #[serde(default, skip_serializing_if = "Absent::absent")]
    pub complete: Absent<bool>,
    #[serde(default, skip_serializing_if = "Absent::absent")]
    pub unknown_bills_count: Absent<i64>,
    #[serde(default, skip_serializing_if = "Absent::absent")]
    pub known_safe_cents: Absent<i64>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct HubDataTsNodesValue {
    pub id: String,
    pub label: String,
    pub path: String,
    pub role: String,
    pub depth: i64,
    pub parent_id: Option<String>,
    pub this_month_cents: i64,
    pub this_month_count: i64,
    pub last_full_cents: Option<i64>,
    pub avg3_cents: Option<i64>,
    pub typical_cents: Option<i64>,
    pub typical_months: i64,
    pub typical_to_day_cents: Option<i64>,
    pub vs_typical_cents: Option<i64>,
    pub all_time_cents: i64,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct HubDataTsTotalsProjectionParts {
    pub bills_cents: i64,
    pub flexible_cents: i64,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct HubDataTsTotals {
    pub this_month_cents: i64,
    pub day: i64,
    pub days: i64,
    pub projection_cents: i64,
    pub projection_parts: HubDataTsTotalsProjectionParts,
    pub typical_cents: Option<i64>,
    pub typical_income_cents: Option<i64>,
    pub last_full_cents: Option<i64>,
    pub income_this_month_cents: i64,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct HubDataTsBasis {
    pub this_month: String,
    pub typical: String,
    pub typical_to_day: String,
    pub avg3: String,
    pub projection: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct HubDataTs {
    pub months: Vec<String>,
    pub current: String,
    pub last_full: Option<String>,
    pub typical_from: Vec<String>,
    pub thin_months: Vec<String>,
    pub recent3: Vec<String>,
    pub by_month: Map<Map<i64>>,
    pub own_by_month: Map<Map<i64>>,
    pub income_by_month: Map<i64>,
    pub transfers_by_month: Map<i64>,
    pub pending_by_month: Map<i64>,
    pub nodes: Map<HubDataTsNodesValue>,
    pub totals: HubDataTsTotals,
    pub basis: HubDataTsBasis,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct HubDataReconcileChecksItem {
    pub id: String,
    pub label: String,
    pub ok: bool,
    pub detail: String,
    pub basis: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct HubDataReconcile {
    pub ok: bool,
    pub checks: Vec<HubDataReconcileChecksItem>,
    pub as_of: String,
    pub transactions: i64,
    pub accounts: i64,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct HubDataFoldersFoldersItem {
    pub id: i64,
    pub owner_id: i64,
    pub visibility: String,
    pub slug: String,
    pub name: String,
    pub color: Option<Value>,
    pub sort: i64,
    pub archived_at: Option<Value>,
    pub created_at: String,
    pub updated_at: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct HubDataFoldersMembersValueItem {
    pub folder_id: i64,
    pub kind: String,
    pub r#ref: String,
    pub mode: String,
    pub created_at: String,
    pub created_by: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct HubDataFoldersFiguresValue {
    pub by_month: Map<i64>,
    pub count_by_month: Map<i64>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct HubDataFoldersRowsValue {
    pub transaction_id: String,
    pub account_id: String,
    pub date: String,
    pub authorized_date: String,
    pub amount_cents: i64,
    pub currency: String,
    pub name: String,
    pub merchant_name: Option<String>,
    pub pending: i64,
    pub pending_transaction_id: Option<Value>,
    pub category_primary: String,
    pub category_detailed: String,
    pub payment_channel: String,
    pub updated_at: String,
    pub logo_url: Option<Value>,
    pub website: Option<Value>,
    pub merchant: String,
    pub merchant_key: String,
    pub category: String,
    pub category_source: String,
    pub note: Option<Value>,
    pub confirmed: bool,
    pub role: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct HubDataFoldersCtxSeriesValue {
    pub series_key: String,
    pub merchant: String,
    pub merchant_key: String,
    pub category: String,
    pub role: String,
    pub kind: String,
    pub cadence: String,
    pub typical_cents: i64,
    pub variable: bool,
    pub first_seen: String,
    pub last_seen: String,
    pub next_expected: Option<String>,
    pub late: bool,
    pub occurrences: i64,
    pub active: bool,
    pub account_id: String,
    pub yearly_cents: i64,
    pub price_change: Option<Value>,
    pub due_day: Option<i64>,
    pub weekday: Option<i64>,
    pub band: bool,
    pub status: Option<Value>,
    pub note: Option<Value>,
    pub cancelled_at: Option<Value>,
    pub charged_after_cancel: bool,
    pub counted: bool,
    #[serde(default, skip_serializing_if = "Absent::absent")]
    pub next_cents: Absent<Option<i64>>,
    #[serde(default, skip_serializing_if = "Absent::absent")]
    pub next_orig_date: Absent<Option<String>>,
    #[serde(default, skip_serializing_if = "Absent::absent")]
    pub uncertain: Absent<Vec<String>>,
    #[serde(default, skip_serializing_if = "Absent::absent")]
    pub projected: Absent<bool>,
    #[serde(default, skip_serializing_if = "Absent::absent")]
    pub rules: Absent<Vec<Value>>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct HubDataFoldersCtxRules {
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct HubDataFoldersCtx {
    pub series: Map<HubDataFoldersCtxSeriesValue>,
    pub bills: Map<Option<String>>,
    pub rules: HubDataFoldersCtxRules,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct HubDataFolders {
    pub folders: Vec<HubDataFoldersFoldersItem>,
    pub members: Map<Vec<HubDataFoldersMembersValueItem>>,
    pub membership: Map<Vec<String>>,
    pub member_counts: Map<Map<i64>>,
    pub figures: Map<HubDataFoldersFiguresValue>,
    pub rows: Map<HubDataFoldersRowsValue>,
    pub ctx: HubDataFoldersCtx,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct HubDataProjectionOccurrencesItem {
    pub key: String,
    pub label: String,
    pub kind: String,
    pub orig_date: String,
    pub date: String,
    pub amount_cents: Option<i64>,
    pub base_cents: Option<i64>,
    pub late: bool,
    pub estimate: bool,
    pub uncertain: Vec<String>,
    pub category: Option<String>,
    pub checking: bool,
    pub source: String,
    pub account_id: Option<String>,
    pub bill_id: Option<i64>,
    pub paycheck: Option<Value>,
    pub paid_early: bool,
    pub rules: Vec<Value>,
    pub cadence: String,
    pub cadence_value: String,
    #[serde(default, skip_serializing_if = "Absent::absent")]
    pub column: Absent<Option<String>>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct HubDataProjectionSeriesValueNext {
    pub key: String,
    pub label: String,
    pub kind: String,
    pub orig_date: String,
    pub date: String,
    pub amount_cents: Option<i64>,
    pub base_cents: Option<i64>,
    pub late: bool,
    pub estimate: bool,
    pub uncertain: Vec<String>,
    pub category: Option<String>,
    pub checking: bool,
    pub source: String,
    pub account_id: Option<String>,
    pub bill_id: Option<i64>,
    pub paycheck: Option<Value>,
    pub paid_early: bool,
    pub rules: Vec<Value>,
    pub cadence: String,
    pub cadence_value: String,
    #[serde(default, skip_serializing_if = "Absent::absent")]
    pub column: Absent<Option<String>>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct HubDataProjectionSeriesValue {
    pub next: Option<HubDataProjectionSeriesValueNext>,
    pub forward_cents: Option<i64>,
    pub rules: Vec<Value>,
    pub count: i64,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct HubDataProjection {
    pub occurrences: Vec<HubDataProjectionOccurrencesItem>,
    pub series: Map<HubDataProjectionSeriesValue>,
    pub unresolved: Vec<Value>,
    pub as_of: String,
    pub horizon: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct HubDataPlannerPayItem {
    pub key: String,
    pub label: String,
    pub cadence: String,
    pub next: String,
    pub last: Option<String>,
    pub amount_cents: Option<i64>,
    pub approx: bool,
    pub source: String,
    pub active: bool,
    pub default: bool,
    pub pay_id: Option<Value>,
    pub basis: String,
    pub deposits: Option<i64>,
    pub cadence_by_payday: Map<String>,
    pub orig_by_payday: Map<String>,
    pub cadence_in_force: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct HubDataPlannerCurrentBillsItem {
    pub key: String,
    pub label: String,
    pub date: String,
    pub orig_date: String,
    pub amount_cents: Option<i64>,
    pub kind: String,
    pub estimate: bool,
    pub late: bool,
    pub uncertain: Vec<String>,
    pub paycheck: Option<Value>,
    pub paid_early: bool,
    pub rules: Vec<Value>,
    pub category: Option<String>,
    pub source: String,
    pub bill_id: Option<i64>,
    pub cadence: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct HubDataPlannerCurrent {
    pub until: String,
    pub now_cents: i64,
    pub bills_cents: i64,
    pub safe_cents: Option<i64>,
    pub bills: Vec<HubDataPlannerCurrentBillsItem>,
    pub state: String,
    pub estimate: bool,
    pub from: Option<String>,
    #[serde(default, skip_serializing_if = "Absent::absent")]
    pub complete: Absent<bool>,
    #[serde(default, skip_serializing_if = "Absent::absent")]
    pub unknown_bills_count: Absent<i64>,
    #[serde(default, skip_serializing_if = "Absent::absent")]
    pub known_safe_cents: Absent<i64>,
    #[serde(default, skip_serializing_if = "Absent::absent")]
    pub excluded_account_ids: Absent<Vec<String>>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct HubDataPlannerColumnsItemBillsItem {
    pub key: String,
    pub label: String,
    pub date: String,
    pub orig_date: String,
    pub amount_cents: Option<i64>,
    pub kind: String,
    pub estimate: bool,
    pub late: bool,
    pub uncertain: Vec<String>,
    pub paycheck: Option<Value>,
    pub paid_early: bool,
    pub rules: Vec<Value>,
    pub category: Option<String>,
    pub source: String,
    pub bill_id: Option<i64>,
    pub cadence: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct HubDataPlannerColumnsItem {
    pub payday: String,
    pub next_payday: String,
    pub pay_cents: Option<i64>,
    pub pay_known: bool,
    pub carry_in_cents: i64,
    pub start_cents: i64,
    pub bills_cents: i64,
    pub left_cents: Option<i64>,
    pub state: String,
    pub short_cents: i64,
    pub bills: Vec<HubDataPlannerColumnsItemBillsItem>,
    pub estimate: bool,
    pub pay_series: Vec<String>,
    pub pay_rules: Vec<Value>,
    #[serde(default, skip_serializing_if = "Absent::absent")]
    pub complete: Absent<bool>,
    #[serde(default, skip_serializing_if = "Absent::absent")]
    pub unknown_bills_count: Absent<i64>,
    #[serde(default, skip_serializing_if = "Absent::absent")]
    pub known_left_cents: Absent<i64>,
    #[serde(default, skip_serializing_if = "Absent::absent")]
    pub carry_complete: Absent<bool>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct HubDataPlannerShort {
    pub payday: Option<String>,
    pub short_cents: i64,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct HubDataPlannerSuggestionRuleOne {
    pub series_key: String,
    pub field: String,
    pub scope: String,
    pub from_date: String,
    pub value: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct HubDataPlannerSuggestionRuleForward {
    pub series_key: String,
    pub field: String,
    pub scope: String,
    pub from_date: String,
    pub value: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct HubDataPlannerSuggestion {
    pub key: String,
    pub label: String,
    pub amount_cents: i64,
    pub date: String,
    pub from_payday: String,
    pub to_payday: String,
    pub rule_one: HubDataPlannerSuggestionRuleOne,
    pub rule_forward: HubDataPlannerSuggestionRuleForward,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct HubDataPlanner {
    pub as_of: String,
    pub horizon: String,
    pub carry: bool,
    pub needs_pay: bool,
    pub pay: Vec<HubDataPlannerPayItem>,
    pub current: HubDataPlannerCurrent,
    pub columns: Vec<HubDataPlannerColumnsItem>,
    pub short: Option<HubDataPlannerShort>,
    pub suggestion: Option<HubDataPlannerSuggestion>,
    pub drift: Vec<Value>,
    pub rules: Vec<Value>,
    pub unresolved_rules: i64,
    pub basis: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct HubDataPaySeriesItem {
    pub key: String,
    pub label: String,
    pub kind: String,
    pub cadence: String,
    pub next: String,
    pub last: Option<String>,
    pub amount_cents: Option<i64>,
    pub approx: bool,
    pub source: String,
    pub active: bool,
    pub default: bool,
    #[serde(default, skip_serializing_if = "Absent::absent")]
    pub deposits: Absent<i64>,
    pub pay_id: Option<Value>,
    pub basis: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct HubDataPayActiveItem {
    pub key: String,
    pub label: String,
    pub kind: String,
    pub cadence: String,
    pub next: String,
    pub last: Option<String>,
    pub amount_cents: Option<i64>,
    pub approx: bool,
    pub source: String,
    pub active: bool,
    pub default: bool,
    #[serde(default, skip_serializing_if = "Absent::absent")]
    pub deposits: Absent<i64>,
    pub pay_id: Option<Value>,
    pub basis: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct HubDataPay {
    pub series: Vec<HubDataPaySeriesItem>,
    pub active: Vec<HubDataPayActiveItem>,
    pub needs_pay: bool,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct HubData {
    pub txns: Vec<HubDataTxnsItem>,
    pub accounts: Vec<HubDataAccountsItem>,
    pub recurring: Vec<HubDataRecurringItem>,
    pub as_of: String,
    pub tax: Vec<HubDataTaxItem>,
    pub merchants: Map<HubDataMerchantsValue>,
    pub sync: HubDataSync,
    pub bills: HubDataBills,
    pub paydays: HubDataPaydays,
    pub safe: HubDataSafe,
    pub ts: HubDataTs,
    pub reconcile: HubDataReconcile,
    pub bank_amounts: Map<i64>,
    pub splits: Map<Value>,
    pub statement_items: Vec<Value>,
    pub folders: HubDataFolders,
    pub rules: Vec<Value>,
    pub entries: Vec<Value>,
    pub entry_match: Map<Value>,
    pub projection: HubDataProjection,
    pub planner: HubDataPlanner,
    pub pay: HubDataPay,
    pub series_rules: Vec<Value>,
}

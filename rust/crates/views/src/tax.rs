use indexmap::IndexMap;
use rusqlite::Connection;
use serde_json::{json, Value};
use std::collections::{HashMap, HashSet};

#[derive(Debug, Clone)]
pub struct Node {
    pub id: String,
    pub parent_id: Option<String>,
    pub label: String,
    pub role: Option<String>,
    pub sort: i64,
    pub archived: bool,
    pub merged_into: Option<String>,
}

#[derive(Debug, Clone, Default)]
pub struct Taxonomy {
    pub nodes: IndexMap<String, Node>,
    children: HashMap<Option<String>, Vec<String>>,
    roles: HashMap<String, String>,
}

fn truthy(v: rusqlite::types::ValueRef) -> bool {
    use rusqlite::types::ValueRef::*;
    match v {
        Null => false,
        Integer(i) => i != 0,
        Real(f) => f != 0.0,
        Text(t) | Blob(t) => !t.is_empty(),
    }
}

impl Taxonomy {
    pub fn load(conn: &Connection) -> rusqlite::Result<Taxonomy> {
        let mut st = conn.prepare("SELECT * FROM taxonomy ORDER BY sort, label")?;
        let cols: Vec<String> = st.column_names().map(|s| s.to_string()).collect();
        let at = |n: &str| cols.iter().position(|c| c == n);
        let (i_id, i_par, i_lab, i_role, i_sort, i_arch, i_merge) =
            (at("id"), at("parent_id"), at("label"), at("role"), at("sort"), at("archived"), at("merged_into"));
        let text = |r: &rusqlite::Row, i: Option<usize>| -> Option<String> {
            i.and_then(|i| r.get_ref(i).ok()).and_then(|v| v.as_str().ok().map(str::to_owned))
        };
        let mut nodes: Vec<Node> = st
            .query_map([], |r| {
                Ok(Node {
                    id: text(r, i_id).unwrap_or_default(),
                    parent_id: text(r, i_par),
                    label: text(r, i_lab).unwrap_or_default(),
                    role: text(r, i_role),
                    sort: i_sort.and_then(|i| r.get_ref(i).ok()).and_then(|v| v.as_i64().ok()).unwrap_or(0),
                    archived: i_arch.and_then(|i| r.get_ref(i).ok()).is_some_and(truthy),
                    merged_into: text(r, i_merge).filter(|s| !s.is_empty()),
                })
            })?
            .collect::<rusqlite::Result<_>>()?;
        nodes.sort_by(|a, b| (a.sort, &a.label).cmp(&(b.sort, &b.label)));
        Ok(Taxonomy::new(nodes))
    }

    pub fn new(list: Vec<Node>) -> Taxonomy {
        let mut t = Taxonomy::default();
        for n in list {
            t.nodes.insert(n.id.clone(), n);
        }
        let ids: Vec<String> = t.nodes.keys().cloned().collect();
        for id in &ids {
            let parent = t.nodes[id].parent_id.clone().filter(|p| t.nodes.contains_key(p));
            if parent.is_none() {
                t.nodes.get_mut(id).unwrap().parent_id = None;
            }
            t.children.entry(parent).or_default().push(id.clone());
        }
        for id in &ids {
            let r = t.resolve_role(id);
            t.roles.insert(id.clone(), r);
        }
        t
    }

    fn resolve_role(&self, nid: &str) -> String {
        let mut seen = HashSet::new();
        let mut cur = Some(nid.to_string());
        while let Some(c) = cur {
            if !seen.insert(c.clone()) {
                break;
            }
            let Some(n) = self.nodes.get(&c) else { break };
            if let Some(r) = n.role.as_ref().filter(|r| !r.is_empty()) {
                return r.clone();
            }
            cur = n.parent_id.clone();
        }
        "unsorted".into()
    }

    pub fn has(&self, nid: &str) -> bool {
        self.nodes.contains_key(nid)
    }

    pub fn role(&self, nid: &str) -> &str {
        self.roles.get(nid).map(String::as_str).unwrap_or("unsorted")
    }

    pub fn label<'a>(&'a self, nid: &'a str) -> &'a str {
        self.nodes.get(nid).map(|n| n.label.as_str()).unwrap_or(nid)
    }

    pub fn active(&self, nid: &str) -> bool {
        self.nodes.get(nid).is_some_and(|n| !n.archived)
    }

    pub fn bucket(&self, nid: &str) -> String {
        let mut cur = nid.to_string();
        let mut seen = HashSet::new();
        while let Some(p) = self.nodes.get(&cur).and_then(|n| n.parent_id.clone()) {
            if !seen.insert(cur.clone()) {
                break;
            }
            cur = p;
        }
        if self.nodes.contains_key(&cur) { cur } else { "other".into() }
    }

    pub fn ancestors(&self, nid: &str) -> Vec<String> {
        let mut out = Vec::new();
        let mut seen = HashSet::new();
        let mut cur = Some(nid.to_string());
        while let Some(c) = cur {
            let Some(n) = self.nodes.get(&c) else { break };
            if !seen.insert(c.clone()) {
                break;
            }
            out.push(c);
            cur = n.parent_id.clone();
        }
        out.reverse();
        out
    }

    pub fn path(&self, nid: &str) -> String {
        if !self.has(nid) {
            return nid.to_string();
        }
        self.ancestors(nid).iter().map(|a| self.label(a)).collect::<Vec<_>>().join(" › ")
    }

    pub fn depth(&self, nid: &str) -> i64 {
        self.ancestors(nid).len() as i64 - 1
    }

    pub fn descendants(&self, nid: &str) -> Vec<String> {
        let mut out = vec![nid.to_string()];
        let mut stack = vec![nid.to_string()];
        while let Some(cur) = stack.pop() {
            if let Some(cs) = self.children.get(&Some(cur)) {
                for c in cs {
                    out.push(c.clone());
                    stack.push(c.clone());
                }
            }
        }
        out
    }

    pub fn kids(&self, nid: Option<&str>) -> Vec<String> {
        self.children
            .get(&nid.map(str::to_string))
            .map(|cs| cs.iter().filter(|c| !self.nodes[*c].archived).cloned().collect())
            .unwrap_or_default()
    }

    pub fn buckets(&self) -> Vec<String> {
        self.kids(None)
    }

    pub fn leaf_for_plaid(&self, primary: Option<&str>, detailed: Option<&str>) -> String {
        let (d, p) = (detailed.unwrap_or(""), primary.unwrap_or(""));
        for (prefix, node) in PLAID_MAP {
            if d.starts_with(prefix) || p == *prefix {
                return if self.has(node) { node.to_string() } else { "other".into() };
            }
        }
        "other".into()
    }

    pub fn normalise(&self, nid: Option<&str>) -> String {
        let mut seen = HashSet::new();
        let mut cur = nid.map(str::to_string);
        while let Some(c) = cur.clone() {
            let Some(n) = self.nodes.get(&c) else { break };
            if !n.archived {
                return c;
            }
            if !seen.insert(c) {
                break;
            }
            cur = n.merged_into.clone().or_else(|| n.parent_id.clone());
        }
        match cur {
            Some(c) if self.active(&c) => c,
            _ => "other".into(),
        }
    }

    pub fn walk(&self, start: Option<&str>) -> Vec<String> {
        let mut out = Vec::new();
        if let Some(cs) = self.children.get(&start.map(str::to_string)) {
            for c in cs {
                out.push(c.clone());
                out.extend(self.walk(Some(c)));
            }
        }
        out
    }

    pub fn as_list(&self) -> Vec<Value> {
        let order: HashMap<String, usize> = self.walk(None).into_iter().enumerate().map(|(i, n)| (n, i)).collect();
        let mut out: Vec<(usize, Value)> = self
            .nodes
            .values()
            .map(|n| {
                let v = json!({"id": n.id, "parent_id": n.parent_id, "label": n.label, "role": self.role(&n.id),
                    "own_role": n.role, "depth": self.depth(&n.id), "path": self.path(&n.id), "archived": n.archived,
                    "sort": n.sort, "bucket": self.bucket(&n.id)});
                (order.get(&n.id).copied().unwrap_or(1_000_000), v)
            })
            .collect();
        out.sort_by_key(|(k, _)| *k);
        out.into_iter().map(|(_, v)| v).collect()
    }
}

pub const PLAID_MAP: &[(&str, &str)] = &[
    ("RENT_AND_UTILITIES_RENT", "rent"),
    ("RENT_AND_UTILITIES_GAS_AND_ELECTRICITY", "utilities.electric"),
    ("RENT_AND_UTILITIES_WATER", "utilities.water"),
    ("RENT_AND_UTILITIES_INTERNET_AND_CABLE", "utilities.internet"),
    ("RENT_AND_UTILITIES_TELEPHONE", "utilities.phone"),
    ("RENT_AND_UTILITIES", "utilities"),
    ("GENERAL_SERVICES_INSURANCE", "insurance"),
    ("FOOD_AND_DRINK_GROCERIES", "groceries"),
    ("FOOD_AND_DRINK_FAST_FOOD", "dining.fast_food"),
    ("FOOD_AND_DRINK_COFFEE", "dining.coffee"),
    ("FOOD_AND_DRINK_RESTAURANT", "dining.restaurants"),
    ("FOOD_AND_DRINK", "dining"),
    ("TRANSPORTATION_GAS", "transport.gas"),
    ("TRANSPORTATION_TAXIS_AND_RIDE_SHARES", "transport.rideshare"),
    ("TRANSPORTATION_PARKING", "transport.car"),
    ("TRANSPORTATION_TOLLS", "transport.car"),
    ("TRANSPORTATION", "transport"),
    ("GENERAL_MERCHANDISE_ONLINE_MARKETPLACES", "shopping.online"),
    ("GENERAL_MERCHANDISE_CLOTHING_AND_ACCESSORIES", "shopping.clothing"),
    ("GENERAL_MERCHANDISE_ELECTRONICS", "tech.gadgets"),
    ("GENERAL_MERCHANDISE", "shopping"),
    ("HOME_IMPROVEMENT", "shopping.home"),
    ("ENTERTAINMENT_TV_AND_MOVIES", "subscriptions.media.streaming"),
    ("ENTERTAINMENT_MUSIC_AND_AUDIO", "subscriptions.media.music"),
    ("ENTERTAINMENT_VIDEO_GAMES", "fun.games"),
    ("ENTERTAINMENT_SPORTING_EVENTS", "fun.events"),
    ("ENTERTAINMENT", "fun"),
    ("MEDICAL_PHARMACIES_AND_SUPPLEMENTS", "health.pharmacy"),
    ("MEDICAL", "health.care"),
    ("PERSONAL_CARE_HAIR_AND_BEAUTY", "personal.hair"),
    ("PERSONAL_CARE_GYMS_AND_FITNESS_CENTERS", "subscriptions.other"),
    ("PERSONAL_CARE", "personal"),
    ("BANK_FEES_INTEREST_CHARGE", "fees.interest"),
    ("BANK_FEES_FOREIGN_TRANSACTION_FEES", "fees.foreign"),
    ("BANK_FEES", "fees.bank"),
    ("INCOME_WAGES", "income.pay"),
    ("INCOME", "income.other"),
    ("TRANSFER_IN_ACCOUNT_TRANSFER", "transfer.own"),
    ("TRANSFER_OUT_ACCOUNT_TRANSFER", "transfer.own"),
    ("TRANSFER_IN", "transfer"),
    ("TRANSFER_OUT", "transfer"),
    ("LOAN_PAYMENTS_CREDIT_CARD_PAYMENT", "transfer.card_payment"),
    ("LOAN_PAYMENTS_EWA", "transfer.advance"),
    ("LOAN_DISBURSEMENTS_EWA", "transfer.advance"),
    ("LOAN_PAYMENTS", "debt.loan"),
    ("LOAN_DISBURSEMENTS", "income.other"),
    ("GENERAL_SERVICES", "personal"),
    ("TRAVEL", "travel"),
    ("GOVERNMENT_AND_NON_PROFIT", "other"),
];
pub const ROLES: &[&str] = &["income", "fixed", "essential", "debt", "subscription", "discretionary", "fees", "unsorted", "transfer"];
pub const OUTFLOW_ROLES: &[&str] = &["fixed", "essential", "debt", "subscription", "discretionary", "fees", "unsorted"];
pub fn role_label(r: &str) -> &'static str {
    match r {
        "income" => "Income",
        "fixed" => "Fixed bills",
        "essential" => "Essentials",
        "debt" => "Debt payments",
        "subscription" => "Subscriptions",
        "discretionary" => "Discretionary",
        "fees" => "Fees & interest",
        "unsorted" => "Unsorted",
        "transfer" => "Transfers",
        _ => "",
    }
}
pub const DEFAULT_NODES: &[(&str, Option<&str>, &str, Option<&str>)] = &[
    ("income", None, "Income", Some("income")),
    ("income.pay", Some("income"), "Paycheck", None),
    ("income.other", Some("income"), "Other income", None),
    ("bills", None, "Fixed bills", Some("fixed")),
    ("rent", Some("bills"), "Rent", None),
    ("utilities", Some("bills"), "Utilities", None),
    ("utilities.electric", Some("utilities"), "Electric", None),
    ("utilities.water", Some("utilities"), "Water", None),
    ("utilities.internet", Some("utilities"), "Internet", None),
    ("utilities.phone", Some("utilities"), "Phone", None),
    ("insurance", Some("bills"), "Insurance", None),
    ("insurance.car", Some("insurance"), "Car insurance", None),
    ("essentials", None, "Essentials", Some("essential")),
    ("groceries", Some("essentials"), "Groceries", None),
    ("transport", Some("essentials"), "Transport", None),
    ("transport.gas", Some("transport"), "Gas", None),
    ("transport.rideshare", Some("transport"), "Rideshare", None),
    ("transport.car", Some("transport"), "Car care, parking, tolls", None),
    ("health", Some("essentials"), "Health", None),
    ("health.pharmacy", Some("health"), "Pharmacy", None),
    ("health.care", Some("health"), "Doctor & dental", None),
    ("household", Some("essentials"), "Household", None),
    ("debt", None, "Debt payments", Some("debt")),
    ("debt.loan", Some("debt"), "Loans", None),
    ("debt.collections", Some("debt"), "Collections & settlements", None),
    ("subscriptions", None, "Subscriptions", Some("subscription")),
    ("subscriptions.tech", Some("subscriptions"), "Tech & AI", None),
    ("subscriptions.tech.ai", Some("subscriptions.tech"), "AI", None),
    ("subscriptions.tech.software", Some("subscriptions.tech"), "Software & SaaS", None),
    ("subscriptions.tech.cloud", Some("subscriptions.tech"), "Hosting & cloud", None),
    ("subscriptions.media", Some("subscriptions"), "Media", None),
    ("subscriptions.media.streaming", Some("subscriptions.media"), "Streaming", None),
    ("subscriptions.media.music", Some("subscriptions.media"), "Music & audio", None),
    ("subscriptions.other", Some("subscriptions"), "Other subscriptions", None),
    ("discretionary", None, "Discretionary", Some("discretionary")),
    ("dining", Some("discretionary"), "Food out", None),
    ("dining.restaurants", Some("dining"), "Restaurants", None),
    ("dining.fast_food", Some("dining"), "Fast food", None),
    ("dining.delivery", Some("dining"), "Delivery", None),
    ("dining.coffee", Some("dining"), "Coffee", None),
    ("shopping", Some("discretionary"), "Shopping", None),
    ("shopping.online", Some("shopping"), "Online", None),
    ("shopping.clothing", Some("shopping"), "Clothing", None),
    ("shopping.home", Some("shopping"), "Home & furniture", None),
    ("tech", Some("discretionary"), "Tech", None),
    ("tech.hardware", Some("tech"), "Hardware & parts", None),
    ("tech.gadgets", Some("tech"), "Gadgets & accessories", None),
    ("fun", Some("discretionary"), "Fun", None),
    ("fun.games", Some("fun"), "Games", None),
    ("fun.events", Some("fun"), "Events & outings", None),
    ("personal", Some("discretionary"), "Personal", None),
    ("personal.hair", Some("personal"), "Hair & grooming", None),
    ("personal.gifts", Some("personal"), "Gifts & giving", None),
    ("travel", Some("discretionary"), "Travel", None),
    ("fees", None, "Fees & interest", Some("fees")),
    ("fees.interest", Some("fees"), "Interest charges", None),
    ("fees.bank", Some("fees"), "Bank & ATM fees", None),
    ("fees.foreign", Some("fees"), "Foreign transaction fees", None),
    ("other", None, "Unsorted", Some("unsorted")),
    ("transfer", None, "Transfers", Some("transfer")),
    ("transfer.own", Some("transfer"), "Between my accounts", None),
    ("transfer.card_payment", Some("transfer"), "Card payments", None),
    ("transfer.advance", Some("transfer"), "Pay advance in and out", None),
    ("transfer.p2p", Some("transfer"), "Zelle, Venmo and the like", None),
    ("transfer.ignored", Some("transfer"), "Ignored (not spending)", None),
];

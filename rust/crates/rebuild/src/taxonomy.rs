use crate::py::{Obj, Py, truthy};
use serde_json::{Value, json};
use foldhash::{HashMap, HashMapExt, HashSet, HashSetExt};

pub const ROLES: [&str; 9] = ["income", "fixed", "essential", "debt", "subscription", "discretionary", "fees", "unsorted", "transfer"];
pub const OUTFLOW_ROLES: [&str; 7] = ["fixed", "essential", "debt", "subscription", "discretionary", "fees", "unsorted"];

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

pub struct Taxonomy {
    pub nodes: crate::py::FastIndexMap<String, Obj>,
    children: HashMap<String, Vec<String>>,
    roots: Vec<String>,
    roles: HashMap<String, String>,
    anc: HashMap<String, Vec<String>>,
    paths: HashMap<String, String>,
}

impl Taxonomy {
    pub fn new(rows: Vec<Value>) -> Taxonomy {
        let rows: Vec<Obj> = rows.into_iter().filter_map(|v| if let Value::Object(o) = v { Some(o) } else { None }).collect();
        let order = crate::py::order(&rows.iter().map(|r| (r.i("sort"), r.s("label"))).collect::<Vec<_>>());
        let rows = crate::py::permute(rows, order);
        let mut nodes: crate::py::FastIndexMap<String, Obj> = Default::default();
        for n in rows {
            let id = n.s("id").to_string();
            nodes.insert(id, n);
        }
        let (mut children, mut roots): (HashMap<String, Vec<String>>, Vec<String>) = (HashMap::new(), Vec::new());
        let ids: HashSet<String> = nodes.keys().cloned().collect();
        for (nid, n) in nodes.iter_mut() {
            let parent = n.os("parent_id").map(str::to_string);
            let parent = match parent {
                Some(p) if ids.contains(&p) => Some(p),
                _ => {
                    n.insert("parent_id".into(), Value::Null);
                    None
                }
            };
            match parent {
                Some(p) => children.entry(p).or_default().push(nid.clone()),
                None => roots.push(nid.clone()),
            }
        }
        let mut t = Taxonomy { nodes, children, roots, roles: HashMap::new(), anc: HashMap::new(), paths: HashMap::new() };
        let roles = t.nodes.keys().map(|k| (k.clone(), t.resolve_role(k))).collect();
        t.roles = roles;
        let anc: HashMap<String, Vec<String>> = t.nodes.keys().map(|k| (k.clone(), t.walk_up(k))).collect();
        t.anc = anc;
        let paths = t.nodes.keys().map(|k| (k.clone(), t.anc[k].iter().map(|a| t.label(a)).collect::<Vec<_>>().join(" › "))).collect();
        t.paths = paths;
        t
    }

    fn resolve_role(&self, nid: &str) -> String {
        let mut seen = HashSet::new();
        let mut cur = Some(nid.to_string());
        while let Some(c) = cur {
            if c.is_empty() || !seen.insert(c.clone()) {
                break;
            }
            let Some(n) = self.nodes.get(&c) else { break };
            if n.t("role") {
                return n.s("role").to_string();
            }
            cur = n.os("parent_id").map(str::to_string);
        }
        "unsorted".into()
    }

    pub fn contains(&self, nid: &str) -> bool {
        self.nodes.contains_key(nid)
    }

    pub fn role(&self, nid: &str) -> &str {
        self.roles.get(nid).map_or("unsorted", String::as_str)
    }

    pub fn label<'a>(&'a self, nid: &'a str) -> &'a str {
        self.nodes.get(nid).map_or(nid, |n| n.s("label"))
    }

    pub fn active(&self, nid: &str) -> bool {
        self.nodes.get(nid).is_some_and(|n| !n.t("archived"))
    }

    fn parent(&self, nid: &str) -> Option<&str> {
        self.nodes.get(nid).and_then(|n| n.os("parent_id"))
    }

    pub fn bucket(&self, nid: &str) -> String {
        let mut cur = nid.to_string();
        let mut seen = HashSet::new();
        while self.nodes.contains_key(&cur) && self.nodes[&cur].t("parent_id") && !seen.contains(&cur) {
            seen.insert(cur.clone());
            cur = self.parent(&cur).unwrap_or("").to_string();
        }
        if self.nodes.contains_key(&cur) { cur } else { "other".into() }
    }

    pub fn ancestors(&self, nid: &str) -> &[String] {
        self.anc.get(nid).map_or(&[], Vec::as_slice)
    }

    fn walk_up(&self, nid: &str) -> Vec<String> {
        let mut out = Vec::new();
        let mut cur = Some(nid.to_string());
        let mut seen = HashSet::new();
        while let Some(c) = cur {
            if !self.nodes.contains_key(&c) || !seen.insert(c.clone()) {
                break;
            }
            cur = self.parent(&c).map(str::to_string);
            out.push(c);
        }
        out.reverse();
        out
    }

    pub fn path(&self, nid: &str) -> String {
        self.paths.get(nid).cloned().unwrap_or_else(|| nid.to_string())
    }

    pub fn depth(&self, nid: &str) -> i64 {
        self.ancestors(nid).len() as i64 - 1
    }

    pub fn descendants(&self, nid: &str) -> Vec<String> {
        let mut out = vec![nid.to_string()];
        let mut stack = vec![nid.to_string()];
        while let Some(cur) = stack.pop() {
            for c in self.kids_of(Some(&cur)) {
                out.push(c.clone());
                stack.push(c.clone());
            }
        }
        out
    }

    fn kids_of(&self, nid: Option<&str>) -> &[String] {
        match nid {
            Some(n) => self.children.get(n).map_or(&[], Vec::as_slice),
            None => &self.roots,
        }
    }

    pub fn kids(&self, nid: Option<&str>) -> Vec<String> {
        self.kids_of(nid).iter().filter(|c| !self.nodes[*c].t("archived")).cloned().collect()
    }

    pub fn child_ids(&self, nid: &str) -> &[String] {
        self.kids_of(Some(nid))
    }

    pub fn buckets(&self) -> Vec<String> {
        self.kids(None)
    }

    pub fn leaf_for_plaid(&self, primary: Option<&str>, detailed: Option<&str>) -> &'static str {
        let (d, p) = (detailed.unwrap_or(""), primary.unwrap_or(""));
        for (prefix, node) in PLAID_MAP.iter() {
            if d.starts_with(prefix) || p == *prefix {
                return if self.contains(node) { node } else { "other" };
            }
        }
        "other"
    }

    pub fn normalise(&self, nid: Option<&str>) -> String {
        let mut seen = HashSet::new();
        let mut cur = nid.map(str::to_string);
        while let Some(c) = cur.clone() {
            let Some(n) = self.nodes.get(&c) else { break };
            if seen.contains(&c) {
                break;
            }
            if !n.t("archived") {
                return c;
            }
            seen.insert(c);
            let next = if n.t("merged_into") { n.at("merged_into") } else { n.at("parent_id") };
            cur = next.as_str().map(str::to_string);
        }
        match cur {
            Some(c) if self.nodes.get(&c).is_some_and(|n| !n.t("archived")) => c,
            _ => "other".into(),
        }
    }

    pub fn walk(&self, start: Option<&str>) -> Vec<String> {
        let mut out = Vec::new();
        for c in self.kids_of(start) {
            out.push(c.clone());
            out.extend(self.walk(Some(c)));
        }
        out
    }

    pub fn as_list(&self) -> Vec<Value> {
        let order: HashMap<String, usize> = self.walk(None).into_iter().enumerate().map(|(i, n)| (n, i)).collect();
        let mut out: Vec<(usize, Value)> = self
            .nodes
            .iter()
            .map(|(nid, n)| {
                let v = json!({"id": nid, "parent_id": n.at("parent_id"), "label": n.at("label"), "role": self.role(nid),
                    "own_role": n.at("role"), "depth": self.depth(nid), "path": self.path(nid),
                    "archived": truthy(n.at("archived")), "sort": if n.t("sort") { n.at("sort").clone() } else { json!(0) },
                    "bucket": self.bucket(nid)});
                (order.get(nid).copied().unwrap_or(1_000_000), v)
            })
            .collect();
        out.sort_by_key(|(k, _)| *k);
        out.into_iter().map(|(_, v)| v).collect()
    }

    pub fn check(&self) -> Vec<String> {
        let mut problems = Vec::new();
        for (nid, n) in &self.nodes {
            if let Some(p) = n.at("parent_id").as_str() {
                if !self.contains(p) {
                    problems.push(format!("{nid}: parent missing"));
                }
            } else if !n.at("parent_id").is_null() {
                problems.push(format!("{nid}: parent missing"));
            }
            if n.t("role") && !ROLES.contains(&n.s("role")) {
                problems.push(format!("{nid}: unknown role"));
            }
            let mut seen = HashSet::new();
            let mut cur = Some(nid.clone());
            while let Some(c) = cur {
                if !seen.insert(c.clone()) {
                    problems.push(format!("{nid}: cycle"));
                    break;
                }
                cur = self.nodes.get(&c).and_then(|x| x.os("parent_id")).map(str::to_string);
            }
        }
        problems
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

pub fn default_rows() -> Vec<Value> {
    DEFAULT_NODES.iter().enumerate().map(|(k, (i, p, l, r))| json!({"id": i, "parent_id": p, "label": l, "role": r, "sort": k})).collect()
}

static SLUG: std::sync::LazyLock<fancy_regex::Regex> = std::sync::LazyLock::new(|| crate::py::re(r"[^a-z0-9]+"));

pub fn slug(label: &str, parent: Option<&str>) -> String {
    let s = crate::py::sub_all(&SLUG, &label.to_lowercase(), "_");
    let s = crate::py::head(s.trim_matches('_'), 32);
    let s = if s.is_empty() { "node" } else { s };
    match parent {
        Some(p) if !p.is_empty() => format!("{p}.{s}"),
        _ => s.to_string(),
    }
}

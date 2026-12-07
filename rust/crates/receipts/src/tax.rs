use std::collections::{HashMap, HashSet};

use indexmap::IndexMap;
use serde_json::Value;

use crate::pyv::{Obj, truthy};

pub struct Tax {
    nodes: IndexMap<String, Obj>,
    children: HashMap<Option<String>, Vec<String>>,
    roles: HashMap<String, String>,
}

impl Tax {
    pub fn from_rows(rows: &[Value]) -> Tax {
        let mut sorted: Vec<&Obj> = rows.iter().filter_map(Value::as_object).collect();
        let sort_of = |n: &Obj| n.get("sort").and_then(Value::as_i64).unwrap_or(0);
        sorted.sort_by(|a, b| {
            (sort_of(a), a.get("label").and_then(Value::as_str))
                .cmp(&(sort_of(b), b.get("label").and_then(Value::as_str)))
        });
        let mut nodes: IndexMap<String, Obj> = IndexMap::new();
        for n in sorted {
            if let Some(id) = n.get("id").and_then(Value::as_str) {
                nodes.insert(id.to_string(), n.clone());
            }
        }
        let ids: HashSet<String> = nodes.keys().cloned().collect();
        let mut children: HashMap<Option<String>, Vec<String>> = HashMap::new();
        for (nid, n) in nodes.iter_mut() {
            let parent = n
                .get("parent_id")
                .and_then(Value::as_str)
                .filter(|p| ids.contains(*p))
                .map(String::from);
            if parent.is_none() {
                n.insert("parent_id".into(), Value::Null);
            }
            children.entry(parent).or_default().push(nid.clone());
        }
        let mut t = Tax {
            nodes,
            children,
            roles: HashMap::new(),
        };
        let roles = t
            .nodes
            .keys()
            .map(|k| (k.clone(), t.resolve_role(k)))
            .collect();
        t.roles = roles;
        t
    }

    fn resolve_role(&self, nid: &str) -> String {
        let mut seen = HashSet::new();
        let mut cur = Some(nid.to_string());
        while let Some(c) = cur.filter(|c| !c.is_empty() && seen.insert(c.clone())) {
            let Some(n) = self.nodes.get(&c) else { break };
            if truthy(n.get("role")) {
                return n["role"].as_str().unwrap_or_default().to_string();
            }
            cur = n.get("parent_id").and_then(Value::as_str).map(String::from);
        }
        "unsorted".into()
    }

    pub fn has(&self, nid: &str) -> bool {
        self.nodes.contains_key(nid)
    }

    pub fn parent(&self, nid: &str) -> Option<&str> {
        self.nodes
            .get(nid)
            .and_then(|n| n.get("parent_id"))
            .and_then(Value::as_str)
    }

    pub fn role(&self, nid: &str) -> &str {
        self.roles.get(nid).map_or("unsorted", String::as_str)
    }

    pub fn label(&self, nid: &str) -> String {
        match self.nodes.get(nid) {
            Some(n) => n
                .get("label")
                .and_then(Value::as_str)
                .unwrap_or_default()
                .to_string(),
            None => nid.to_string(),
        }
    }

    pub fn active(&self, nid: &str) -> bool {
        self.nodes
            .get(nid)
            .is_some_and(|n| !truthy(n.get("archived")))
    }

    fn ancestors(&self, nid: &str) -> Vec<String> {
        let mut out = vec![];
        let mut seen = HashSet::new();
        let mut cur = Some(nid.to_string());
        while let Some(c) = cur.filter(|c| self.nodes.contains_key(c) && seen.insert(c.clone())) {
            cur = self.parent(&c).map(String::from);
            out.push(c);
        }
        out.reverse();
        out
    }

    pub fn path(&self, nid: &str) -> String {
        if !self.has(nid) {
            return nid.to_string();
        }
        self.ancestors(nid)
            .iter()
            .map(|a| self.label(a))
            .collect::<Vec<_>>()
            .join(" › ")
    }

    pub fn descendants(&self, nid: &str) -> Vec<String> {
        let mut out = vec![nid.to_string()];
        let mut stack = vec![nid.to_string()];
        while let Some(cur) = stack.pop() {
            for c in self.children.get(&Some(cur)).map_or(&[][..], Vec::as_slice) {
                out.push(c.clone());
                stack.push(c.clone());
            }
        }
        out
    }

    pub fn buckets(&self) -> Vec<String> {
        self.children
            .get(&None)
            .map_or(&[][..], Vec::as_slice)
            .iter()
            .filter(|c| !truthy(self.nodes[c.as_str()].get("archived")))
            .cloned()
            .collect()
    }

    pub fn normalise(&self, nid: Option<&str>) -> String {
        let mut seen = HashSet::new();
        let mut cur = nid.map(String::from);
        while let Some(c) = cur
            .clone()
            .filter(|c| self.nodes.contains_key(c) && !seen.contains(c))
        {
            let n = &self.nodes[&c];
            if !truthy(n.get("archived")) {
                return c;
            }
            seen.insert(c);
            cur = [n.get("merged_into"), n.get("parent_id")]
                .into_iter()
                .find(|v| truthy(*v))
                .and_then(|v| v.and_then(Value::as_str))
                .map(String::from);
        }
        match cur {
            Some(c) if self.active(&c) => c,
            _ => "other".into(),
        }
    }
}

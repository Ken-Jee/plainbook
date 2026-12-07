use std::collections::{HashMap, HashSet};

#[derive(Clone, Copy, PartialEq)]
pub enum Nargs {
    One,
    Opt,
    Star,
    Zero,
    Parser,
}

#[derive(Clone, Copy, PartialEq)]
enum Kind {
    Help,
    Store,
    True,
    Sub,
}

#[derive(Clone, Debug, PartialEq)]
pub enum Val {
    None,
    Bool(bool),
    Int(i128),
    Str(String),
    List(Vec<String>),
}

pub struct Act {
    opts: Vec<&'static str>,
    dest: &'static str,
    kind: Kind,
    nargs: Nargs,
    choices: Option<Vec<String>>,
    int: bool,
    required: bool,
    help: Option<&'static str>,
    metavar: Option<&'static str>,
    default: Val,
}

impl Act {
    fn new(opts: Vec<&'static str>, dest: &'static str, kind: Kind, nargs: Nargs, default: Val) -> Act {
        Act { opts, dest, kind, nargs, choices: None, int: false, required: false, help: None, metavar: None, default }
    }

    pub fn opt(name: &'static str) -> Act {
        Act::new(vec![name], dest_of(name), Kind::Store, Nargs::One, Val::None)
    }

    pub fn flag(name: &'static str) -> Act {
        Act::new(vec![name], dest_of(name), Kind::True, Nargs::Zero, Val::Bool(false))
    }

    pub fn pos(name: &'static str) -> Act {
        let mut a = Act::new(vec![], name, Kind::Store, Nargs::One, Val::None);
        a.required = true;
        a
    }

    pub fn nargs(mut self, n: Nargs) -> Act {
        self.nargs = n;
        if self.opts.is_empty() && matches!(n, Nargs::Opt | Nargs::Star) {
            self.required = false;
        }
        self
    }

    pub fn int(mut self) -> Act {
        self.int = true;
        self
    }

    pub fn required(mut self) -> Act {
        self.required = true;
        self
    }

    pub fn help(mut self, h: &'static str) -> Act {
        self.help = Some(h);
        self
    }

    pub fn metavar(mut self, m: &'static str) -> Act {
        self.metavar = Some(m);
        self
    }

    pub fn choices(mut self, c: &[&str]) -> Act {
        self.choices = Some(c.iter().map(|s| s.to_string()).collect());
        self
    }

    pub fn default(mut self, v: Val) -> Act {
        self.default = v;
        self
    }

    fn name(&self) -> String {
        if !self.opts.is_empty() {
            return self.opts.join("/");
        }
        self.metavar.unwrap_or(self.dest).to_string()
    }
}

fn dest_of(opt: &'static str) -> &'static str {
    match opt {
        "--help" => "help",
        _ => {
            let s: &'static str = opt.trim_start_matches('-');
            Box::leak(s.replace('-', "_").into_boxed_str())
        }
    }
}

pub struct Parser {
    pub prog: String,
    acts: Vec<Act>,
    groups: Vec<(bool, Vec<usize>)>,
    subs: Vec<(&'static str, Parser)>,
    sub_help: Vec<(&'static str, &'static str)>,
    raw: bool,
}

pub struct Exit {
    pub code: i32,
    pub out: String,
    pub err: String,
}

enum Flow {
    Arg(Option<String>, String),
    Exit(Exit),
}

fn arg_err<T>(act: Option<&Act>, msg: impl Into<String>) -> Result<T, Flow> {
    Err(Flow::Arg(act.map(Act::name), msg.into()))
}

pub type Ns = HashMap<&'static str, Val>;

type OptTuple = (Option<usize>, String, Option<String>, Option<String>);

impl Parser {
    pub fn new(prog: &str) -> Parser {
        let help = Act::new(vec!["-h", "--help"], "help", Kind::Help, Nargs::Zero, Val::None).help("show this help message and exit");
        Parser { prog: prog.to_string(), acts: vec![help], groups: vec![], subs: vec![], sub_help: vec![], raw: false }
    }

    pub fn add(&mut self, a: Act) -> &mut Parser {
        self.acts.push(a);
        self
    }

    pub fn group(&mut self, required: bool, acts: Vec<Act>) -> &mut Parser {
        let mut idx = vec![];
        for a in acts {
            idx.push(self.acts.len());
            self.acts.push(a);
        }
        self.groups.push((required, idx));
        self
    }

    pub fn subparsers(&mut self, dest: &'static str) {
        let mut a = Act::new(vec![], dest, Kind::Sub, Nargs::Parser, Val::None);
        a.required = true;
        a.choices = Some(vec![]);
        self.acts.push(a);
    }

    pub fn sub(&mut self, name: &'static str, help: Option<&'static str>) -> &mut Parser {
        let prog = format!("{} {name}", self.prog);
        if let Some(h) = help {
            self.sub_help.push((name, h));
        }
        if let Some(a) = self.acts.iter_mut().find(|a| a.kind == Kind::Sub) {
            a.choices.get_or_insert_with(Vec::new).push(name.to_string());
        }
        self.subs.push((name, Parser::new(&prog)));
        &mut self.subs.last_mut().expect("just pushed").1
    }

    pub fn raw_ints(mut self) -> Parser {
        self.raw = true;
        for (_, sub) in &mut self.subs {
            sub.raw = true;
        }
        self
    }

    pub fn canonical(&self, cmd: &str, ns: &Ns) -> Vec<String> {
        let Some((_, sub)) = self.subs.iter().find(|(n, _)| *n == cmd) else { return Vec::new() };
        let (mut out, mut pos) = (Vec::new(), Vec::new());
        for a in &sub.acts {
            let v = ns.get(a.dest).unwrap_or(&Val::None);
            let text = match v {
                Val::Str(s) => Some(s.clone()),
                Val::Int(n) => Some(n.to_string()),
                Val::List(l) if a.opts.is_empty() => {
                    pos.extend(l.iter().cloned());
                    None
                }
                _ => None,
            };
            match (a.kind, a.opts.last(), text) {
                (Kind::True, Some(o), _) if v.on() => out.push(o.to_string()),
                (Kind::Store, Some(o), Some(t)) => out.push(format!("{o}={t}")),
                (Kind::Store, None, Some(t)) => pos.push(t),
                _ => {}
            }
        }
        if pos.iter().any(|p| p.starts_with('-')) {
            out.push("--".into());
        }
        out.extend(pos);
        out
    }

    pub fn parse_args(&self, args: &[String]) -> Result<Ns, Exit> {
        let (ns, extras) = self.parse_known(args)?;
        if !extras.is_empty() {
            return Err(self.error(&format!("unrecognized arguments: {}", extras.join(" "))));
        }
        Ok(ns)
    }

    fn parse_known(&self, args: &[String]) -> Result<(Ns, Vec<String>), Exit> {
        let mut ns = Ns::new();
        for a in &self.acts {
            if a.kind != Kind::Help {
                ns.insert(a.dest, a.default.clone());
            }
        }
        let mut unrecognized = vec![];
        match self.parse_inner(args, &mut ns, &mut unrecognized) {
            Ok(mut extras) => {
                extras.extend(unrecognized);
                Ok((ns, extras))
            }
            Err(Flow::Exit(e)) => Err(e),
            Err(Flow::Arg(name, msg)) => Err(self.error(&match name {
                Some(n) => format!("argument {n}: {msg}"),
                None => msg,
            })),
        }
    }

    fn error(&self, msg: &str) -> Exit {
        Exit { code: 2, out: String::new(), err: format!("{}{}: error: {msg}\n", self.format_usage(), self.prog) }
    }

    fn option_map(&self) -> Vec<(&'static str, usize)> {
        let mut m = vec![];
        for (i, a) in self.acts.iter().enumerate() {
            for o in &a.opts {
                m.push((*o, i));
            }
        }
        m
    }

    fn parse_optional(&self, s: &str) -> Result<Option<Vec<OptTuple>>, Flow> {
        let map = self.option_map();
        let find = |o: &str| map.iter().find(|(k, _)| *k == o).map(|x| x.1);
        if s.is_empty() || !s.starts_with('-') {
            return Ok(None);
        }
        if let Some(i) = find(s) {
            return Ok(Some(vec![(Some(i), s.to_string(), None, None)]));
        }
        if s.chars().count() == 1 {
            return Ok(None);
        }
        if let Some((o, arg)) = s.split_once('=')
            && let Some(i) = find(o) {
                return Ok(Some(vec![(Some(i), o.to_string(), Some("=".into()), Some(arg.to_string()))]));
            }
        let mut out = vec![];
        let second = s.chars().nth(1).unwrap_or(' ');
        let (prefix, sep, explicit) = match s.split_once('=') {
            Some((p, e)) => (p, Some("=".to_string()), Some(e.to_string())),
            None => (s, None, None),
        };
        if second == '-' {
            for (o, i) in &map {
                if o.starts_with(prefix) {
                    out.push((Some(*i), o.to_string(), sep.clone(), explicit.clone()));
                }
            }
        } else {
            let cut = s.char_indices().nth(2).map_or(s.len(), |x| x.0);
            let (short, short_arg) = s.split_at(cut);
            for (o, i) in &map {
                if *o == short {
                    out.push((Some(*i), o.to_string(), Some(String::new()), Some(short_arg.to_string())));
                } else if o.starts_with(prefix) {
                    out.push((Some(*i), o.to_string(), sep.clone(), explicit.clone()));
                }
            }
        }
        if !out.is_empty() {
            return Ok(Some(out));
        }
        let mut cs = s.chars().skip(1);
        let negative = match cs.next() {
            Some('.') => cs.next().is_some_and(|c| views::unicode::digit(c).is_some()),
            Some(c) => views::unicode::digit(c).is_some(),
            None => false,
        };
        if negative || s.contains(' ') {
            return Ok(None);
        }
        Ok(Some(vec![(None, s.to_string(), None, None)]))
    }

    fn parse_inner(&self, args: &[String], ns: &mut Ns, unrecognized: &mut Vec<String>) -> Result<Vec<String>, Flow> {
        let mut conflicts: HashMap<usize, Vec<usize>> = HashMap::new();
        for (_, g) in &self.groups {
            for (k, a) in g.iter().enumerate() {
                let c = conflicts.entry(*a).or_default();
                c.extend(&g[..k]);
                c.extend(&g[k + 1..]);
            }
        }
        let mut opt_at: HashMap<usize, Vec<OptTuple>> = HashMap::new();
        let mut pattern = String::new();
        let mut i = 0;
        while i < args.len() {
            if args[i] == "--" {
                pattern.push('-');
                pattern.extend(std::iter::repeat_n('A', args.len() - i - 1));
                break;
            }
            match self.parse_optional(&args[i])? {
                None => pattern.push('A'),
                Some(t) => {
                    opt_at.insert(i, t);
                    pattern.push('O');
                }
            }
            i += 1;
        }
        let pat: Vec<char> = pattern.chars().collect();
        let mut st = State { seen: HashSet::new(), seen_non_default: HashSet::new(), extras: vec![] };
        let mut positionals: Vec<usize> = (0..self.acts.len()).filter(|&i| self.acts[i].opts.is_empty()).collect();
        let max_opt = opt_at.keys().max().map_or(-1, |m| *m as i64);
        let mut start = 0usize;
        while (start as i64) <= max_opt {
            let mut next = start;
            while (next as i64) <= max_opt && !opt_at.contains_key(&next) {
                next += 1;
            }
            if start != next {
                let end = self.consume_positionals(start, args, &pat, &mut positionals, ns, &mut st, &conflicts, unrecognized)?;
                if end > start {
                    start = end;
                    continue;
                }
                start = end;
            }
            if !opt_at.contains_key(&start) {
                st.extras.extend(args[start..next].iter().cloned());
                start = next;
            }
            start = self.consume_optional(start, args, &pat, &opt_at, ns, &mut st, &conflicts, unrecognized)?;
        }
        let stop = self.consume_positionals(start, args, &pat, &mut positionals, ns, &mut st, &conflicts, unrecognized)?;
        st.extras.extend(args[stop..].iter().cloned());
        let missing: Vec<String> =
            (0..self.acts.len()).filter(|i| !st.seen.contains(i) && self.acts[*i].required).map(|i| self.acts[i].name()).collect();
        if !missing.is_empty() {
            return arg_err(None, format!("the following arguments are required: {}", missing.join(", ")));
        }
        for (req, g) in &self.groups {
            if *req && !g.iter().any(|a| st.seen_non_default.contains(a)) {
                let names: Vec<String> = g.iter().map(|a| self.acts[*a].name()).collect();
                return arg_err(None, format!("one of the arguments {} is required", names.join(" ")));
            }
        }
        Ok(st.extras)
    }

    #[allow(clippy::too_many_arguments)]
    fn consume_optional(
        &self,
        at: usize,
        args: &[String],
        pat: &[char],
        opt_at: &HashMap<usize, Vec<OptTuple>>,
        ns: &mut Ns,
        st: &mut State,
        conflicts: &HashMap<usize, Vec<usize>>,
        unrecognized: &mut Vec<String>,
    ) -> Result<usize, Flow> {
        let tuples = &opt_at[&at];
        if tuples.len() > 1 {
            let names: Vec<&str> = tuples.iter().map(|t| t.1.as_str()).collect();
            return arg_err(None, format!("ambiguous option: {} could match {}", args[at], names.join(", ")));
        }
        let (mut action, mut opt, mut sep, mut explicit) = tuples[0].clone();
        let mut pending: Vec<(usize, Vec<String>)> = vec![];
        let stop;
        loop {
            let Some(a) = action else {
                st.extras.push(args[at].clone());
                return Ok(at + 1);
            };
            let act = &self.acts[a];
            if let Some(ex) = explicit.clone() {
                let count = match_opt(act.nargs, &['A'], act)?;
                if count == 0 && !opt[1..].starts_with('-') && !ex.is_empty() {
                    if sep.as_deref().is_some_and(|s| !s.is_empty()) || ex.starts_with('-') {
                        return arg_err(Some(act), format!("ignored explicit argument {}", super::py::repr_str(&ex)));
                    }
                    pending.push((a, vec![]));
                    let first = ex.chars().next().unwrap_or(' ');
                    opt = format!("-{first}");
                    let rest = &ex[first.len_utf8()..];
                    match self.option_map().iter().find(|(k, _)| *k == opt) {
                        Some((_, i)) => {
                            action = Some(*i);
                            if rest.is_empty() {
                                sep = None;
                                explicit = None;
                            } else if let Some(r) = rest.strip_prefix('=') {
                                sep = Some("=".into());
                                explicit = Some(r.to_string());
                            } else {
                                sep = Some(String::new());
                                explicit = Some(rest.to_string());
                            }
                        }
                        None => {
                            st.extras.push(format!("-{ex}"));
                            stop = at + 1;
                            break;
                        }
                    }
                } else if count == 1 {
                    pending.push((a, vec![ex]));
                    stop = at + 1;
                    break;
                } else {
                    return arg_err(Some(act), format!("ignored explicit argument {}", super::py::repr_str(&ex)));
                }
            } else {
                let count = match_opt(act.nargs, &pat[at + 1..], act)?;
                pending.push((a, args[at + 1..at + 1 + count].to_vec()));
                stop = at + 1 + count;
                break;
            }
        }
        for (a, vals) in pending {
            self.take(a, vals, ns, st, conflicts, unrecognized)?;
        }
        Ok(stop)
    }

    #[allow(clippy::too_many_arguments)]
    fn consume_positionals(
        &self,
        mut at: usize,
        args: &[String],
        pat: &[char],
        positionals: &mut Vec<usize>,
        ns: &mut Ns,
        st: &mut State,
        conflicts: &HashMap<usize, Vec<usize>>,
        unrecognized: &mut Vec<String>,
    ) -> Result<usize, Flow> {
        let counts = self.match_partial(positionals, &pat[at..]);
        for (k, n) in counts.iter().enumerate() {
            let a = positionals[k];
            let mut vals: Vec<String> = args[at..at + n].to_vec();
            if self.acts[a].nargs == Nargs::Parser {
                if pat.get(at) == Some(&'-') {
                    vals.remove(0);
                }
            } else if pat[at..at + n].contains(&'-')
                && let Some(p) = vals.iter().position(|v| v == "--") {
                    vals.remove(p);
                }
            at += n;
            self.take(a, vals, ns, st, conflicts, unrecognized)?;
        }
        positionals.drain(..counts.len());
        Ok(at)
    }

    fn match_partial(&self, positionals: &[usize], pat: &[char]) -> Vec<usize> {
        for i in (1..=positionals.len()).rev() {
            let groups: Vec<Vec<El>> = positionals[..i].iter().map(|a| pos_pattern(self.acts[*a].nargs)).collect();
            if let Some(mut res) = match_groups(&groups, pat) {
                let end: usize = res.iter().sum();
                if end < pat.len() && pat[end] == 'O' {
                    while res.last() == Some(&0) {
                        res.pop();
                    }
                }
                return res;
            }
        }
        vec![]
    }

    fn take(
        &self,
        a: usize,
        vals: Vec<String>,
        ns: &mut Ns,
        st: &mut State,
        conflicts: &HashMap<usize, Vec<usize>>,
        unrecognized: &mut Vec<String>,
    ) -> Result<(), Flow> {
        let act = &self.acts[a];
        st.seen.insert(a);
        let value = self.values(act, &vals)?;
        if !act.opts.is_empty() || !vals.is_empty() {
            st.seen_non_default.insert(a);
            for c in conflicts.get(&a).into_iter().flatten() {
                if st.seen_non_default.contains(c) {
                    return arg_err(Some(act), format!("not allowed with argument {}", self.acts[*c].name()));
                }
            }
        }
        match act.kind {
            Kind::Help => Err(Flow::Exit(Exit { code: 0, out: self.format_help(), err: String::new() })),
            Kind::True => {
                ns.insert(act.dest, Val::Bool(true));
                Ok(())
            }
            Kind::Store => {
                ns.insert(act.dest, value);
                Ok(())
            }
            Kind::Sub => {
                let name = vals[0].clone();
                ns.insert(act.dest, Val::Str(name.clone()));
                let sub = &self.subs.iter().find(|(n, _)| *n == name).expect("checked choice").1;
                let (sns, extras) = sub.parse_known(&vals[1..]).map_err(Flow::Exit)?;
                ns.extend(sns);
                unrecognized.extend(extras);
                Ok(())
            }
        }
    }

    fn values(&self, act: &Act, vals: &[String]) -> Result<Val, Flow> {
        match act.nargs {
            Nargs::Opt if vals.is_empty() => Ok(act.default.clone()),
            Nargs::Star if vals.is_empty() && act.opts.is_empty() => Ok(match &act.default {
                Val::None => Val::List(vec![]),
                d => d.clone(),
            }),
            Nargs::One | Nargs::Opt if vals.len() == 1 => {
                let v = self.value(act, &vals[0])?;
                self.check(act, &vals[0])?;
                Ok(v)
            }
            Nargs::Parser => {
                self.check(act, &vals[0])?;
                Ok(Val::List(vals.to_vec()))
            }
            _ => {
                for v in vals {
                    self.value(act, v)?;
                    self.check(act, v)?;
                }
                Ok(Val::List(vals.to_vec()))
            }
        }
    }

    fn value(&self, act: &Act, s: &str) -> Result<Val, Flow> {
        if !act.int {
            return Ok(Val::Str(s.to_string()));
        }
        match crate::writes::py_int(s) {
            Some(_) if self.raw => Ok(Val::Str(s.to_string())),
            Some(n) => Ok(Val::Int(n)),
            None => arg_err(Some(act), format!("invalid int value: {}", super::py::repr_str(s))),
        }
    }

    fn check(&self, act: &Act, v: &str) -> Result<(), Flow> {
        let Some(c) = &act.choices else { return Ok(()) };
        if c.iter().any(|x| x == v) {
            return Ok(());
        }
        let list: Vec<String> = c.iter().map(|x| super::py::repr_str(x)).collect();
        arg_err(Some(act), format!("invalid choice: {} (choose from {})", super::py::repr_str(v), list.join(", ")))
    }


    fn width() -> usize {
        let env = std::env::var("COLUMNS").ok().and_then(|v| views::unicode::int(&v)).filter(|n| *n > 0);
        let cols = env.unwrap_or_else(|| {
            let mut ws = libc::winsize { ws_row: 0, ws_col: 0, ws_xpixel: 0, ws_ypixel: 0 };
            let ok = unsafe { libc::ioctl(1, libc::TIOCGWINSZ, &mut ws) } == 0;
            if ok && ws.ws_col > 0 { ws.ws_col as i64 } else { 80 }
        });
        (cols - 2).max(1) as usize
    }

    fn metavar(&self, act: &Act, default: &str) -> String {
        if let Some(m) = act.metavar {
            return m.to_string();
        }
        match &act.choices {
            Some(c) => format!("{{{}}}", c.join(",")),
            None => default.to_string(),
        }
    }

    fn format_args(&self, act: &Act, default: &str) -> String {
        let m = self.metavar(act, default);
        match act.nargs {
            Nargs::One => m,
            Nargs::Opt => format!("[{m}]"),
            Nargs::Star => format!("[{m} ...]"),
            Nargs::Parser => format!("{m} ..."),
            Nargs::Zero => String::new(),
        }
    }

    fn upper(act: &Act) -> String {
        act.dest.to_uppercase()
    }

    fn usage_parts(&self) -> (Vec<String>, usize) {
        let mut group_of: HashMap<usize, usize> = HashMap::new();
        for (g, (_, acts)) in self.groups.iter().enumerate() {
            for a in acts {
                group_of.insert(*a, g);
            }
        }
        let mut pending: Vec<usize> = (0..self.acts.len()).collect();
        fn take(a: usize, pending: &mut Vec<usize>) -> bool {
            match pending.iter().position(|x| *x == a) {
                Some(p) => {
                    pending.remove(p);
                    true
                }
                None => false,
            }
        }
        let mut positionals: Vec<(Option<bool>, Vec<usize>)> = vec![];
        for a in 0..self.acts.len() {
            if self.acts[a].opts.is_empty() {
                take(a, &mut pending);
                positionals.push((None, vec![a]));
            }
        }
        let mut optionals: Vec<(Option<bool>, Vec<usize>)> = vec![];
        for a in 0..self.acts.len() {
            if !self.acts[a].opts.is_empty() && pending.contains(&a) {
                take(a, &mut pending);
                match group_of.get(&a) {
                    Some(g) => {
                        let (req, acts) = &self.groups[*g];
                        let mut ga = vec![a];
                        for b in acts {
                            if take(*b, &mut pending) {
                                ga.push(*b);
                            }
                        }
                        optionals.push((Some(*req), ga));
                    }
                    None => optionals.push((None, vec![a])),
                }
            }
        }
        let mut parts: Vec<String> = vec![];
        let mut pos_start = None;
        let n_opt = optionals.len();
        for (i, (required, group)) in optionals.into_iter().chain(positionals).enumerate() {
            let start = parts.len();
            if i == n_opt {
                pos_start = Some(start);
            }
            let in_group = group.len() > 1;
            let required = required.unwrap_or(false);
            for a in &group {
                let act = &self.acts[*a];
                let mut part = if act.opts.is_empty() {
                    self.format_args(act, act.dest)
                } else if act.nargs == Nargs::Zero {
                    act.opts[0].to_string()
                } else {
                    format!("{} {}", act.opts[0], self.format_args(act, &Self::upper(act)))
                };
                if !act.opts.is_empty() && !(act.required || required || in_group) {
                    part = format!("[{part}]");
                }
                parts.push(part);
            }
            if in_group {
                parts[start] = format!("{}{}", if required { "(" } else { "[" }, parts[start]);
                let last = parts.len() - 1;
                for p in &mut parts[start..last] {
                    p.push_str(" |");
                }
                parts[last].push_str(if required { ")" } else { "]" });
            }
        }
        let n = parts.len();
        (parts, pos_start.unwrap_or(n))
    }

    fn usage_text(&self) -> String {
        let width = Self::width();
        let prefix = "usage: ";
        let prog = self.prog.clone();
        let (parts, pos_start) = self.usage_parts();
        let mut all = vec![prog.clone()];
        all.extend(parts.iter().cloned());
        let mut usage = all.join(" ");
        let text_width = width;
        if clen(prefix) + clen(&usage) > text_width {
            let opt_parts = &parts[..pos_start];
            let pos_parts = &parts[pos_start..];
            let get_lines = |parts: &[String], indent: &str, prefix: Option<&str>| -> Vec<String> {
                let mut lines = vec![];
                let mut line: Vec<&str> = vec![];
                let indent_len = clen(indent);
                let mut line_len = match prefix {
                    Some(p) => clen(p) as i64 - 1,
                    None => indent_len as i64 - 1,
                };
                for part in parts {
                    let pl = clen(part) as i64;
                    if line_len + 1 + pl > text_width as i64 && !line.is_empty() {
                        lines.push(format!("{indent}{}", line.join(" ")));
                        line.clear();
                        line_len = indent_len as i64 - 1;
                    }
                    line.push(part);
                    line_len += pl + 1;
                }
                if !line.is_empty() {
                    lines.push(format!("{indent}{}", line.join(" ")));
                }
                if prefix.is_some() {
                    lines[0] = lines[0].chars().skip(indent_len).collect();
                }
                lines
            };
            let prog_len = clen(&prog);
            let lines: Vec<String> = if (clen(prefix) + prog_len) as f64 <= 0.75 * text_width as f64 {
                let indent = " ".repeat(clen(prefix) + prog_len + 1);
                let mut head = vec![prog.clone()];
                if !opt_parts.is_empty() {
                    head.extend(opt_parts.iter().cloned());
                    let mut l = get_lines(&head, &indent, Some(prefix));
                    l.extend(get_lines(pos_parts, &indent, None));
                    l
                } else if !pos_parts.is_empty() {
                    head.extend(pos_parts.iter().cloned());
                    get_lines(&head, &indent, Some(prefix))
                } else {
                    vec![prog.clone()]
                }
            } else {
                let indent = " ".repeat(clen(prefix));
                let mut l = get_lines(&parts, &indent, None);
                if l.len() > 1 {
                    l = get_lines(opt_parts, &indent, None);
                    l.extend(get_lines(pos_parts, &indent, None));
                }
                let mut out = vec![prog.clone()];
                out.extend(l);
                out
            };
            usage = lines.join("\n");
        }
        format!("{prefix}{usage}\n\n")
    }

    pub fn format_usage(&self) -> String {
        finish(&self.usage_text())
    }

    fn invocation(&self, act: &Act) -> String {
        if act.opts.is_empty() {
            return self.metavar(act, act.dest);
        }
        if act.nargs == Nargs::Zero {
            return act.opts.join(", ");
        }
        format!("{} {}", act.opts.join(", "), self.format_args(act, &Self::upper(act)))
    }

    pub fn format_help(&self) -> String {
        let width = Self::width();
        let max_help = 24usize.min((width as i64 - 20).max(4) as usize);
        let mut max_len = 0;
        let sections: [(&str, Vec<usize>); 2] = [
            ("positional arguments", (0..self.acts.len()).filter(|i| self.acts[*i].opts.is_empty()).collect()),
            ("options", (0..self.acts.len()).filter(|i| !self.acts[*i].opts.is_empty()).collect()),
        ];
        for (_, acts) in &sections {
            for a in acts {
                max_len = max_len.max(clen(&self.invocation(&self.acts[*a])) + 2);
                if self.acts[*a].kind == Kind::Sub {
                    for (name, _) in &self.sub_help {
                        max_len = max_len.max(clen(name) + 4);
                    }
                }
            }
        }
        let help_pos = (max_len + 2).min(max_help);
        let mut out = self.usage_text();
        for (title, acts) in &sections {
            let mut body = String::new();
            for a in acts {
                let act = &self.acts[*a];
                body += &format_action(&self.invocation(act), act.help, 2, help_pos, width);
                if act.kind == Kind::Sub {
                    for (name, h) in &self.sub_help {
                        body += &format_action(name, Some(h), 4, help_pos, width);
                    }
                }
            }
            if !body.is_empty() {
                out += &format!("\n{title}:\n{body}\n");
            }
        }
        finish(&out)
    }
}

struct State {
    seen: HashSet<usize>,
    seen_non_default: HashSet<usize>,
    extras: Vec<String>,
}

fn clen(s: &str) -> usize {
    s.chars().count()
}

fn finish(s: &str) -> String {
    let mut out = String::new();
    let mut nl = 0;
    for c in s.chars() {
        if c == '\n' {
            nl += 1;
            continue;
        }
        if nl > 0 {
            out.push_str(if nl >= 2 { "\n\n" } else { "\n" });
            nl = 0;
        }
        out.push(c);
    }
    let out = out.trim_matches('\n').to_string();
    if out.is_empty() { out } else { out + "\n" }
}

fn format_action(header: &str, help: Option<&str>, indent: usize, help_pos: usize, width: usize) -> String {
    let help_width = (width as i64 - help_pos as i64).max(11) as usize;
    let action_width = help_pos as i64 - indent as i64 - 2;
    let pad = " ".repeat(indent);
    let Some(help) = help.filter(|h| !h.is_empty()) else {
        return format!("{pad}{header}\n");
    };
    let (mut out, first_indent) = if clen(header) as i64 <= action_width {
        let fill = " ".repeat(action_width as usize - clen(header));
        (format!("{pad}{header}{fill}  "), 0)
    } else {
        (format!("{pad}{header}\n"), help_pos)
    };
    if !help.trim().is_empty() {
        let text = help.split_whitespace().collect::<Vec<_>>().join(" ");
        let lines = wrap(&text, help_width);
        if let Some((first, rest)) = lines.split_first() {
            out += &format!("{}{first}\n", " ".repeat(first_indent));
            for l in rest {
                out += &format!("{}{l}\n", " ".repeat(help_pos));
            }
        }
    } else if !out.ends_with('\n') {
        out.push('\n');
    }
    out
}

fn is_word(c: char) -> bool {
    c.is_alphanumeric() || c == '_'
}

fn is_letter(c: char) -> bool {
    is_word(c) && views::unicode::digit(c).is_none()
}

fn is_word_punct(c: char) -> bool {
    is_word(c) || "!\"'&.,?".contains(c)
}

fn chunks(text: &str) -> Vec<String> {
    let c: Vec<char> = text.chars().collect();
    let ws = |x: char| " \t\n\x0b\x0c\r".contains(x);
    let at = |i: i64| -> Option<char> { if i >= 0 { c.get(i as usize).copied() } else { None } };
    let dashes_then_word = |q: usize| -> bool {
        let mut k = q;
        while c.get(k) == Some(&'-') {
            k += 1;
        }
        k - q >= 2 && c.get(k).is_some_and(|x| is_word(*x))
    };
    let mut out = vec![];
    let mut p = 0;
    while p < c.len() {
        if ws(c[p]) {
            let mut q = p;
            while q < c.len() && ws(c[q]) {
                q += 1;
            }
            out.push(c[p..q].iter().collect());
            p = q;
            continue;
        }
        if at(p as i64 - 1).is_some_and(is_word_punct) && dashes_then_word(p) {
            let mut q = p;
            while c.get(q) == Some(&'-') {
                q += 1;
            }
            out.push(c[p..q].iter().collect());
            p = q;
            continue;
        }
        let mut q = p + 1;
        let end = loop {
            if q > c.len() {
                break c.len();
            }
            let lt = |i: i64| at(i).is_some_and(is_letter);
            let qi = q as i64;
            if q < c.len() && !ws(c[q]) && c[q] == '-' {
                let behind = (lt(qi - 2) && lt(qi - 1)) || (lt(qi - 3) && at(qi - 2) == Some('-') && lt(qi - 1));
                let ahead = lt(qi + 1) && (lt(qi + 2) || (at(qi + 2) == Some('-') && lt(qi + 3)));
                if behind && ahead {
                    break q + 1;
                }
            }
            if q == c.len() || ws(c[q]) {
                break q;
            }
            if at(qi - 1).is_some_and(is_word_punct) && dashes_then_word(q) {
                break q;
            }
            q += 1;
        };
        out.push(c[p..end].iter().collect());
        p = end;
    }
    out
}

pub fn wrap(text: &str, width: usize) -> Vec<String> {
    let mut rev: Vec<String> = chunks(text);
    rev.reverse();
    let mut lines: Vec<String> = vec![];
    while !rev.is_empty() {
        let mut cur: Vec<String> = vec![];
        let mut cur_len = 0;
        if rev.last().is_some_and(|c| c.trim().is_empty()) && !lines.is_empty() {
            rev.pop();
        }
        while let Some(c) = rev.last() {
            let l = clen(c);
            if cur_len + l <= width {
                cur_len += l;
                cur.push(rev.pop().expect("non-empty"));
            } else {
                break;
            }
        }
        if rev.last().is_some_and(|c| clen(c) > width) {
            let space_left = if width < 1 { 1 } else { width - cur_len };
            let chunk: Vec<char> = rev.last().expect("non-empty").chars().collect();
            let mut end = space_left;
            if chunk.len() > space_left
                && let Some(h) = chunk[..space_left].iter().rposition(|x| *x == '-')
                    && h > 0 && chunk[..h].iter().any(|x| *x != '-') {
                        end = h + 1;
                    }
            cur.push(chunk[..end].iter().collect());
            *rev.last_mut().expect("non-empty") = chunk[end..].iter().collect();
        }
        if cur.last().is_some_and(|c| c.trim().is_empty()) {
            cur.pop();
        }
        if !cur.is_empty() {
            lines.push(cur.concat());
        }
    }
    lines
}

#[derive(Clone, Copy)]
struct El {
    set: &'static str,
    min: usize,
    max: usize,
}

const INF: usize = usize::MAX;

fn el(set: &'static str, min: usize, max: usize) -> El {
    El { set, min, max }
}

fn pos_pattern(n: Nargs) -> Vec<El> {
    match n {
        Nargs::One => vec![el("-", 0, INF), el("A", 1, 1), el("-", 0, INF)],
        Nargs::Opt => vec![el("-", 0, INF), el("A", 0, 1), el("-", 0, INF)],
        Nargs::Star => vec![el("-", 0, INF), el("A-", 0, INF)],
        Nargs::Parser => vec![el("-", 0, INF), el("A", 1, 1), el("-AO", 0, INF)],
        Nargs::Zero => vec![el("-", 0, INF)],
    }
}

fn match_opt(n: Nargs, pat: &[char], act: &Act) -> Result<usize, Flow> {
    let lead = pat.iter().take_while(|c| **c == 'A').count();
    match n {
        Nargs::One if lead >= 1 => Ok(1),
        Nargs::One => arg_err(Some(act), "expected one argument"),
        Nargs::Opt => Ok(lead.min(1)),
        Nargs::Star => Ok(lead),
        Nargs::Zero | Nargs::Parser => Ok(0),
    }
}

fn match_groups(groups: &[Vec<El>], pat: &[char]) -> Option<Vec<usize>> {
    let flat: Vec<(usize, El)> = groups.iter().enumerate().flat_map(|(g, els)| els.iter().map(move |e| (g, *e))).collect();
    let mut lens = vec![0usize; flat.len()];
    fn go(flat: &[(usize, El)], k: usize, pos: usize, pat: &[char], lens: &mut [usize]) -> bool {
        if k == flat.len() {
            return true;
        }
        let e = flat[k].1;
        let mut avail = 0;
        while pos + avail < pat.len() && avail < e.max && e.set.contains(pat[pos + avail]) {
            avail += 1;
        }
        if avail < e.min {
            return false;
        }
        for n in (e.min..=avail).rev() {
            lens[k] = n;
            if go(flat, k + 1, pos + n, pat, lens) {
                return true;
            }
        }
        false
    }
    if !go(&flat, 0, 0, pat, &mut lens) {
        return None;
    }
    let mut out = vec![0; groups.len()];
    for (i, (g, _)) in flat.iter().enumerate() {
        out[*g] += lens[i];
    }
    Some(out)
}

impl Val {
    pub fn str(&self) -> Option<&str> {
        match self {
            Val::Str(s) => Some(s),
            _ => None,
        }
    }

    pub fn on(&self) -> bool {
        matches!(self, Val::Bool(true))
    }

    pub fn int(&self) -> Option<i128> {
        match self {
            Val::Int(n) => Some(*n),
            _ => None,
        }
    }
}

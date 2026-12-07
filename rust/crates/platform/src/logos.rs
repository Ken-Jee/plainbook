use regex::Regex;
use serde_json::{Value, json};
use std::path::Path;
use std::{collections::BTreeMap, io::Read};
use url::Url;
use views::py::{Get, truthy};

const MAX_BYTES: usize = 256_000;
const MAX_PX: u64 = 512;

fn le(b: &[u8]) -> u64 {
    b.iter().rev().fold(0, |a, x| a << 8 | *x as u64)
}

fn be(b: &[u8]) -> u64 {
    b.iter().fold(0, |a, x| a << 8 | *x as u64)
}

pub fn dims(d: &[u8]) -> Option<(u64, u64)> {
    if d.starts_with(b"\x89PNG\r\n\x1a\n") && d.len() >= 24 {
        return Some((be(&d[16..20]), be(&d[20..24])));
    }
    if d.starts_with(b"RIFF") && d.get(8..12) == Some(b"WEBP") && d.len() >= 30 {
        return match &d[12..16] {
            b"VP8X" => Some((1 + le(&d[24..27]), 1 + le(&d[27..30]))),
            b"VP8L" => {
                let b = le(&d[21..25]);
                Some((1 + (b & 0x3FFF), 1 + ((b >> 14) & 0x3FFF)))
            }
            b"VP8 " => Some((le(&d[26..28]) & 0x3FFF, le(&d[28..30]) & 0x3FFF)),
            _ => None,
        };
    }
    if d.starts_with(b"\xff\xd8") {
        let mut i = 2;
        while i + 9 < d.len() {
            if d[i] != 0xFF {
                return None;
            }
            let (m, ln) = (d[i + 1], be(&d[i + 2..i + 4]) as usize);
            if matches!(m, 0xC0..=0xC2) {
                return Some((be(&d[i + 7..i + 9]), be(&d[i + 5..i + 7])));
            }
            i += 2 + ln;
        }
    }
    None
}

pub fn raster(d: &[u8]) -> Option<&'static str> {
    if d.len() > MAX_BYTES {
        return None;
    }
    let ext = if d.starts_with(b"\x89PNG\r\n\x1a\n") {
        "png"
    } else if d.starts_with(b"\xff\xd8\xff") {
        "jpg"
    } else if d.starts_with(b"RIFF") && d.get(8..12) == Some(b"WEBP") {
        "webp"
    } else {
        return None;
    };
    dims(d)
        .filter(|(w, h)| *w.min(h) > 0 && *w.max(h) <= MAX_PX)
        .map(|_| ext)
}

pub fn cached_file(data_dir: &Path, name: &str) -> Option<(Vec<u8>, &'static str)> {
    if !views::status::logo_name(name) {
        return None;
    }
    let p = data_dir.join("logos").join(name);
    let meta = std::fs::symlink_metadata(&p).ok()?;
    if !meta.is_file() || meta.len() > MAX_BYTES as u64 {
        return None;
    }
    let data = std::fs::read(&p).ok()?;
    let ext = raster(&data)?;
    let ctype = match ext {
        "png" => "image/png",
        "jpg" => "image/jpeg",
        _ => "image/webp",
    };
    name.ends_with(&format!(".{ext}")).then_some((data, ctype))
}

pub fn same_site(raw: &str, domain: &str) -> bool {
    Url::parse(raw).ok().is_some_and(|u| {
        u.scheme() == "https"
            && !domain.is_empty()
            && u.host_str()
                .is_some_and(|h| h == domain || h.ends_with(&format!(".{domain}")))
    })
}
pub fn plaid_logo_ok(raw: &Value) -> bool {
    raw.as_str()
        .and_then(|s| Url::parse(s).ok())
        .is_some_and(|u| {
            u.scheme() == "https"
                && u.host_str().is_some_and(|h| h.ends_with(".plaid.com"))
                && u.username().is_empty()
                && u.password().is_none()
                && u.port_or_known_default() == Some(443)
        })
}
pub fn site_domain(raw: &str) -> Option<String> {
    let s = raw.trim().to_lowercase();
    let host = s
        .strip_prefix("https://")
        .or_else(|| s.strip_prefix("http://"))
        .unwrap_or(&s)
        .split('/')
        .next()
        .unwrap_or("");
    let host = host.strip_prefix("www.").unwrap_or(host);
    (host.len() <= 253
        && Regex::new(r"\A[a-z0-9-]+(\.[a-z0-9-]+)+\z")
            .unwrap()
            .is_match(host))
    .then(|| host.to_string())
}
pub fn candidates(name: &str) -> Vec<String> {
    let slug = name
        .to_lowercase()
        .chars()
        .filter(|c| c.is_ascii_alphanumeric())
        .collect::<String>();
    if slug.len() >= 3 {
        vec![format!("{slug}.com")]
    } else {
        vec![]
    }
}
pub fn names_merchant(title: &str, name: &str) -> bool {
    if Regex::new(r"(?i)for sale|buy this domain|domain (is )?(may be )?for sale|parked|hugedomains|sedo|afternic|dan\.com|godaddy|this domain|coming soon|under construction|marketplace|welcome to|domain name").unwrap().is_match(title){return false;}
    let title = title.to_lowercase();
    let title = Regex::new(r"\b[a-z0-9-]+\.(com|net|org|co|io|us|info|biz)\b")
        .unwrap()
        .replace_all(&title, " ");
    let split = Regex::new(r"[^a-z0-9]+").unwrap();
    let words = split.split(&title).collect::<Vec<_>>();
    let name = name.to_lowercase();
    let tokens = split
        .split(&name)
        .filter(|w| {
            w.len() >= 3
                && ![
                    "inc", "llc", "ltd", "corp", "the", "and", "com", "usa", "co",
                ]
                .contains(w)
                && !w.bytes().all(|b| b.is_ascii_digit())
        })
        .collect::<Vec<_>>();
    !tokens.is_empty() && tokens.iter().all(|w| words.contains(w))
}
pub fn merchants(txns: &[Value]) -> Vec<Value> {
    let mut groups = indexmap::IndexMap::<
        String,
        (
            usize,
            String,
            indexmap::IndexMap<String, usize>,
            indexmap::IndexMap<String, usize>,
        ),
    >::new();
    let skip=Regex::new(r"(?i)\b(deposit|transfer|zelle|venmo|payment|debit|credit|ach|pos|atm|withdrawal|interest|fee|payroll|refund|cash)\b").unwrap();
    for t in txns {
        let (key, name) = (t.s("merchant_key"), t.s("merchant"));
        if key.is_empty()
            || name.is_empty()
            || ["income", "transfer"].contains(&t.s("role"))
            || !rebuild::engine::is_spend(t)
            || skip.is_match(name)
        {
            continue;
        }
        let row = groups.entry(key.into()).or_default();
        row.0 += 1;
        row.1 = name.into();
        if plaid_logo_ok(t.at("logo_url")) {
            *row.2.entry(t.s("logo_url").into()).or_default() += 1;
        }
        if let Some(domain) = site_domain(t.s("website")) {
            *row.3.entry(domain).or_default() += 1;
        }
    }
    let mut groups = groups.into_iter().collect::<Vec<_>>();
    groups.sort_by_key(|(_, v)| std::cmp::Reverse(v.0));
    groups
        .into_iter()
        .map(|(key, (_, name, logos, sites))| {
            let common = |rows: indexmap::IndexMap<String, usize>| {
                rows.into_iter()
                    .enumerate()
                    .max_by_key(|(i, (_, n))| (*n, std::cmp::Reverse(*i)))
                    .map(|(_, r)| r.0)
            };
            json!({"key":key,"name":name,"logo_url":common(logos),"website":common(sites)})
        })
        .collect()
}
pub type Getter<'a> =
    dyn FnMut(&str, usize, &str) -> Result<(String, Vec<u8>, String), String> + 'a;
pub fn http_get(
    raw: &str,
    limit: usize,
    domain: &str,
) -> Result<(String, Vec<u8>, String), String> {
    let cfg = ureq::Agent::config_builder()
        .http_status_as_error(false)
        .max_redirects(0)
        .proxy(None)
        .timeout_global(Some(std::time::Duration::from_secs(6)))
        .build();
    // Logos come from public merchant sites only: never this machine or the local network.
    let agent = crate::net::public_agent(cfg, false);
    let mut url = raw.to_string();
    for _ in 0..=10 {
        if !same_site(&url, domain) {
            return Err("off-site url refused".into());
        }
        let mut response=agent.get(&url).header("User-Agent","Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1").header("Accept","*/*").call().map_err(|_|"OSError")?;
        let status = response.status().as_u16();
        if [301, 302, 303, 307, 308].contains(&status) {
            let target = response
                .headers()
                .get("Location")
                .and_then(|s| s.to_str().ok())
                .ok_or("HTTPError")?;
            url = Url::parse(&url)
                .ok()
                .and_then(|u| u.join(target).ok())
                .ok_or("HTTPError")?
                .to_string();
            continue;
        }
        if !(200..300).contains(&status) {
            return Err("HTTPError".into());
        }
        let ct = response
            .headers()
            .get("Content-Type")
            .and_then(|s| s.to_str().ok())
            .unwrap_or("")
            .to_string();
        let mut data = vec![];
        response
            .body_mut()
            .as_reader()
            .take(limit as u64 + 1)
            .read_to_end(&mut data)
            .map_err(|_| "OSError")?;
        return Ok((url, data, ct));
    }
    Err("HTTPError".into())
}
fn image(get: &mut Getter<'_>, url: &str, domain: &str) -> Option<Vec<u8>> {
    let (final_url, data, _) = get(url, MAX_BYTES, domain).ok()?;
    (same_site(&final_url, domain) && raster(&data).is_some()).then_some(data)
}
pub fn from_plaid(get: &mut Getter<'_>, url: &str) -> Option<Vec<u8>> {
    if !plaid_logo_ok(&json!(url)) {
        return None;
    }
    let u = Url::parse(url).ok()?;
    image(get, url, u.host_str()?)
}
pub fn from_site(
    get: &mut Getter<'_>,
    domain: &str,
    name: &str,
) -> (Option<Vec<u8>>, Option<String>, String) {
    let (final_url, body, _) = match get(&format!("https://{domain}/"), 1_500_000, domain) {
        Ok(r) => r,
        Err(e) => return (None, None, format!("home: {e}")),
    };
    if !same_site(&final_url, domain) {
        return (None, None, "left the site".into());
    }
    let doc =
        scraper::Html::parse_document(&String::from_utf8_lossy(&body[..body.len().min(400_000)]));
    let title = doc
        .select(&scraper::Selector::parse("title").unwrap())
        .flat_map(|el| el.text())
        .collect::<String>();
    let site = doc
        .select(&scraper::Selector::parse("meta").unwrap())
        .filter(|el| {
            el.value()
                .attr("property")
                .is_some_and(|s| s.eq_ignore_ascii_case("og:site_name"))
        })
        .filter_map(|el| el.value().attr("content"))
        .last()
        .unwrap_or("");
    if !names_merchant(&format!("{title} {site}"), name) {
        return (
            None,
            None,
            "title does not name the merchant (or a parked page)".into(),
        );
    }
    let mut icons = vec![];
    for el in doc.select(&scraper::Selector::parse("link").unwrap()) {
        let rel = el.value().attr("rel").unwrap_or("").to_lowercase();
        let href = el.value().attr("href").unwrap_or("");
        let lower = href.to_lowercase();
        let file = lower.split('?').next().unwrap_or("");
        if !rel.contains("icon")
            || href.is_empty()
            || file.ends_with(".svg")
            || file.ends_with(".ico")
        {
            continue;
        }
        let size = Regex::new(r"(\d+)x\d+")
            .unwrap()
            .captures_iter(el.value().attr("sizes").unwrap_or(""))
            .filter_map(|c| c[1].parse::<u64>().ok())
            .max()
            .unwrap_or(0);
        icons.push((rel.contains("apple-touch-icon"), size, href.to_string()));
    }
    icons.sort_by(|a, b| (b.0, b.1).cmp(&(a.0, a.1)));
    let base = match Url::parse(&final_url) {
        Ok(u) => u,
        Err(_) => return (None, None, "left the site".into()),
    };
    let urls = icons
        .iter()
        .map(|(_, _, href)| href.as_str())
        .chain(std::iter::once("/apple-touch-icon.png"))
        .filter_map(|href| base.join(href).ok());
    for url in urls.take(4) {
        if same_site(url.as_str(), domain) {
            if let Some(data) = image(get, url.as_str(), domain) {
                return (Some(data), Some(url.to_string()), String::new());
            }
        }
    }
    (None, None, "no usable icon".into())
}
fn write(path: &Path, data: &[u8]) -> Result<(), String> {
    use std::{
        io::Write,
        os::unix::fs::{OpenOptionsExt, PermissionsExt},
    };
    let temp = path.with_file_name(format!(
        "{}.tmp",
        path.file_name().unwrap_or_default().to_string_lossy()
    ));
    let mut file = std::fs::OpenOptions::new()
        .create(true)
        .truncate(true)
        .write(true)
        .mode(0o600)
        .open(&temp)
        .map_err(|e| e.to_string())?;
    file.write_all(data).map_err(|e| e.to_string())?;
    std::fs::set_permissions(&temp, std::fs::Permissions::from_mode(0o600))
        .map_err(|e| e.to_string())?;
    std::fs::rename(temp, path).map_err(|e| e.to_string())
}
pub fn run(
    txns: &[Value],
    data: &Path,
    max: i64,
    retry: bool,
    dry: bool,
    get: Option<&mut Getter<'_>>,
    stamp: Option<&str>,
) -> Result<Value, String> {
    if get.is_none() && !dry && std::env::var("MONEYHUB_LOGOS").as_deref() != Ok("1") {
        return Ok(json!({"merchants":0,"disabled":"logo fetching is off (set MONEYHUB_LOGOS=1)"}));
    }
    let mut default_get = http_get;
    let get = get.unwrap_or(&mut default_get);
    let dir = data.join("logos");
    hub_store::hubdb::private_dir(&dir).map_err(|e| e.to_string())?;
    let path = dir.join("manifest.json");
    let mut manifest = if path.is_file() {
        serde_json::from_slice::<Value>(&std::fs::read(&path).map_err(|e| e.to_string())?)
            .map_err(|e| e.to_string())?
    } else {
        json!({})
    };
    let overrides = data.join("logo-overrides.json");
    let overrides = if overrides.is_file() {
        serde_json::from_slice::<Value>(&std::fs::read(overrides).map_err(|e| e.to_string())?)
            .map_err(|e| e.to_string())?
    } else {
        json!({})
    };
    let overrides = overrides
        .as_object()
        .into_iter()
        .flatten()
        .filter(|(_, v)| v.is_null() || v.is_string())
        .map(|(k, v)| {
            (
                k.clone(),
                if truthy(v) {
                    site_domain(v.as_str().unwrap_or(""))
                        .map(Value::String)
                        .unwrap_or(Value::Null)
                } else {
                    Value::Null
                },
            )
        })
        .collect::<serde_json::Map<_, _>>();
    let stamp = stamp.map(str::to_string).unwrap_or_else(crate::now);
    let mut counts = BTreeMap::<&str, i64>::new();
    let mut tries = 0;
    for m in merchants(txns) {
        let key = m.s("key");
        let prev = manifest.get(key).cloned().unwrap_or(Value::Null);
        let absent = json!("-");
        let over = overrides.get(key).unwrap_or(&absent);
        if truthy(&prev)
            && (truthy(prev.at("file")) || !retry)
            && prev.get("override").unwrap_or(&absent) == over
            && (truthy(prev.at("file")) || prev.at("plaid") == m.at("logo_url"))
        {
            *counts.entry("cached").or_default() += 1;
            continue;
        }
        if tries >= max {
            *counts.entry("left").or_default() += 1;
            continue;
        }
        tries += 1;
        if dry {
            *counts.entry("would_try").or_default() += 1;
            continue;
        }
        let mut rec = json!({"at":stamp,"tried":[],"plaid":m.at("logo_url")});
        let (mut bytes, mut src) = (None, None);
        if let Some(override_value) = overrides.get(key) {
            rec["override"] = override_value.clone();
            if override_value.is_null() {
                rec["miss"] = json!("override: no logo");
            } else {
                let (got, url, why) =
                    from_site(get, override_value.as_str().unwrap_or(""), m.s("name"));
                bytes = got;
                src = url;
                rec["tried"] = json!(["override"]);
                rec["source"] = json!("override");
                rec["miss"] = json!(why);
            }
        } else {
            if let Some(url) = m.at("logo_url").as_str() {
                bytes = from_plaid(get, url);
                src = Some(url.to_string());
                rec["tried"].as_array_mut().unwrap().push(json!("plaid"));
                rec["source"] = json!("plaid");
                rec["miss"] = json!("plaid logo unusable");
            }
            let sites = m
                .at("website")
                .as_str()
                .map(|s| (s.to_string(), "website"))
                .into_iter()
                .chain(candidates(m.s("name")).into_iter().map(|s| (s, "guess")));
            let mut domains = vec![];
            for (domain, how) in sites {
                if bytes.is_some() || domain.is_empty() || domains.contains(&domain) {
                    continue;
                }
                domains.push(domain.clone());
                rec["domains"] = json!(domains);
                let (got, url, why) = from_site(get, &domain, m.s("name"));
                bytes = got;
                src = url;
                rec["tried"].as_array_mut().unwrap().push(json!(how));
                rec["source"] = json!(how);
                rec["miss"] = json!(why);
            }
        }
        if let Some(bytes) = bytes.filter(|b| raster(b).is_some()) {
            let file = format!("{}.{}", &crate::hash(key)[..16], raster(&bytes).unwrap());
            if prev.at("file").is_string()
                && prev.s("file") != file
                && views::status::logo_name(prev.s("file"))
            {
                let _ = std::fs::remove_file(dir.join(prev.s("file")));
            }
            write(&dir.join(&file), &bytes)?;
            rec.as_object_mut().unwrap().remove("miss");
            rec["file"] = json!(file);
            rec["source_url"] = json!(src);
            rec["sha256"] = json!(crate::hash(&bytes));
            *counts.entry("found").or_default() += 1;
        } else {
            if prev.at("file").is_string() && overrides.contains_key(key) {
                if views::status::logo_name(prev.s("file")) {
                    let _ = std::fs::remove_file(dir.join(prev.s("file")));
                }
            } else if truthy(prev.at("file")) {
                for k in ["file", "source_url", "sha256", "source"] {
                    if let Some(v) = prev.get(k) {
                        rec[k] = v.clone();
                    }
                }
            }
            *counts.entry("miss").or_default() += 1;
        }
        manifest[key] = rec;
    }
    if !dry {
        write(
            &path,
            &serde_json::to_vec_pretty(&manifest).map_err(|e| e.to_string())?,
        )?;
    }
    let mut result = json!({"merchants":counts.values().sum::<i64>(),"with_logo":manifest.as_object().into_iter().flatten().filter(|(_,v)|truthy(v.at("file"))).count()});
    for (name, n) in counts {
        if n != 0 {
            result[name] = json!(n);
        }
    }
    Ok(result)
}

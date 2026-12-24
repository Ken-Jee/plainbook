use crate::Result;
use base64::{Engine, engine::general_purpose::{STANDARD, URL_SAFE}};
use openssl::{hash::MessageDigest,pkey::PKey,sign::Signer,symm::{Cipher,decrypt,encrypt}};
use rusqlite::{Connection, params};
use std::time::{SystemTime,UNIX_EPOCH};
use views::dt::Dt;

pub(crate) fn mac(key:&[u8],data:&[u8])->Result<Vec<u8>>{let key=PKey::hmac(key).map_err(|e|e.to_string())?;let mut s=Signer::new(MessageDigest::sha256(),&key).map_err(|e|e.to_string())?;s.update(data).map_err(|e|e.to_string())?;s.sign_to_vec().map_err(|e|e.to_string())}
pub(crate) fn same(a:&[u8],b:&[u8])->bool{if a.len()!=b.len(){return false;}a.iter().zip(b).fold(0u8,|n,(a,b)|n|(a^b))==0}

pub struct TokenCipher([u8;32]);
impl TokenCipher{
    pub fn new(raw:&str)->Result<Self>{let bytes=URL_SAFE.decode(raw).map_err(|_|"the bank key must be a 32-byte url-safe base64 Fernet key")?;Ok(Self(bytes.try_into().map_err(|_|"the bank key must be a 32-byte url-safe base64 Fernet key")?))}
    pub fn from_env()->Result<Self>{let key=crate::bank_key::load()?.ok_or("no bank key: set MONEYHUB_BANK_KEY or MONEYHUB_BANK_KEY_FILE, or start `plainbook sync --watch` once to make one; it belongs to the sync process only")?;Self::new(&key)}
    pub fn encrypt(&self,plain:&str)->Result<String>{
        if plain.is_empty(){return Err("nothing to encrypt".into());}
        let mut iv=[0;16];getrandom::fill(&mut iv).map_err(|_|"random source unavailable")?;
        let stamp=SystemTime::now().duration_since(UNIX_EPOCH).map_err(|e|e.to_string())?.as_secs();
        let mut body=vec![0x80];body.extend_from_slice(&stamp.to_be_bytes());body.extend_from_slice(&iv);
        body.extend(encrypt(Cipher::aes_128_cbc(),&self.0[16..],Some(&iv),plain.as_bytes()).map_err(|e|e.to_string())?);
        body.extend(mac(&self.0[..16],&body)?);Ok(format!("fernet:1:{}",URL_SAFE.encode(body)))
    }
    pub fn decrypt(&self,blob:&str)->Result<String>{
        let text=blob.strip_prefix("fernet:1:").ok_or("the stored bank credential is not encrypted for this process")?;
        let fail="the stored bank credential cannot be opened with this key";
        let bytes=URL_SAFE.decode(text).map_err(|_|fail)?;
        if bytes.len()<73||bytes[0]!=0x80{return Err(fail.into());}let end=bytes.len()-32;
        if !same(&mac(&self.0[..16],&bytes[..end])?,&bytes[end..]){return Err(fail.into());}
        let plain=decrypt(Cipher::aes_128_cbc(),&self.0[16..],Some(&bytes[9..25]),&bytes[25..end]).map_err(|_|fail)?;
        String::from_utf8(plain).map_err(|_|fail.into())
    }
}

/// Cost for new password hashes (2^17, current guidance for scrypt with r=8, p=1).
pub const SCRYPT_N: u64 = 1 << 17;
/// Weakest cost still accepted for a supplied or stored hash.
pub const MIN_SCRYPT_N: u64 = 1 << 14;
const HASH_LEN: usize = 32;
const MIN_SALT: usize = 16;
const MAX_SCRYPT_MEMORY: u64 = 1 << 30;

fn maxmem(n:u64,r:u64,p:u64)->u64{128*r*(n+2)+128*r*p+(1<<20)}
fn derive(password:&str,salt:&[u8],n:u64,r:u64,p:u64,out:&mut [u8])->bool{openssl::pkcs5::scrypt(password.as_bytes(),salt,n,r,p,maxmem(n,r,p),out).is_ok()}

pub fn verifier(password:&str)->Result<String>{verifier_with(password,SCRYPT_N)}
fn verifier_with(password:&str,n:u64)->Result<String>{let mut salt=[0;MIN_SALT];getrandom::fill(&mut salt).map_err(|_|"random source unavailable")?;let mut raw=[0;HASH_LEN];if !derive(password,&salt,n,8,1,&mut raw){return Err("password hash unavailable".into());}Ok(format!("scrypt${n}$8$1${}${}",STANDARD.encode(salt),STANDARD.encode(raw)))}

pub fn parse(encoded:&str)->Result<(u64,u64,u64,Vec<u8>,Vec<u8>)>{
    let p:Vec<_>=encoded.split('$').collect();if p.len()!=6||p[0]!="scrypt"{return Err("expected scrypt$N$r$p$salt$hash".into());}
    let n=p[1].parse::<u64>().map_err(|_|"the scrypt cost is not a number")?;let r=p[2].parse::<u64>().map_err(|_|"the scrypt cost is not a number")?;let par=p[3].parse::<u64>().map_err(|_|"the scrypt cost is not a number")?;
    if !(MIN_SCRYPT_N..=1048576).contains(&n)||!n.is_power_of_two(){return Err("scrypt N must be a power of two between 16384 and 1048576; make a new hash with `plainbook passwd-hash`".into());}
    if !(1..=16).contains(&r)||!(1..=4).contains(&par){return Err("scrypt r or p is out of range".into());}
    if 128*r*n>MAX_SCRYPT_MEMORY{return Err("scrypt N and r need more than 1 GiB of memory".into());}
    let salt=STANDARD.decode(p[4]).map_err(|_|"the salt or hash is not base64")?;let hash=STANDARD.decode(p[5]).map_err(|_|"the salt or hash is not base64")?;
    if salt.len()<MIN_SALT{return Err("the salt must be at least 16 bytes; make a new hash with `plainbook passwd-hash`".into());}
    if hash.len()!=HASH_LEN{return Err("the hash must be 32 bytes; make a new hash with `plainbook passwd-hash`".into());}
    Ok((n,r,par,salt,hash))
}

pub fn check(password:&str,encoded:&str)->bool{let Ok((n,r,p,salt,want))=parse(encoded)else{return false};let mut got=vec![0;want.len()];derive(password,&salt,n,r,p,&mut got)&&same(&got,&want)}

fn epoch(s:&str)->Option<i64>{let dt=Dt::parse(s)?;let epoch=Dt::parse("1970-01-01T00:00:00+00:00")?;Some(dt.minus(&epoch)?/1000000)}
fn stamp(t:i64)->Result<String>{Ok(Dt::parse("1970-01-01T00:00:00+00:00").and_then(|e|e.plus(t.saturating_mul(1000000))).ok_or("lockout date overflow")?.isoformat())}
fn seconds()->i64{SystemTime::now().duration_since(UNIX_EPOCH).map_or(0,|d|d.as_secs()as i64)}

/// The `login_attempts` row that counts failed sign-ins from every address together.
pub const ALL: &str = "*";
/// After this many failures with no quiet gap of `ALL_QUIET_S`, every password attempt waits `ALL_GAP_S`.
pub const ALL_FAILURES: i64 = 20;
pub const ALL_QUIET_S: i64 = 600;
pub const ALL_GAP_S: i64 = 5;

/// No lock lasts longer. One that seems to was saved while the clock was wrong, and must not keep the owner out.
const MAX_LOCK_S: i64 = 900;
fn wait(conn:&Connection,key:&str,now:i64)->i64{let until:Option<String>=conn.query_row("SELECT locked_until FROM login_attempts WHERE ip=?",[key],|r|r.get(0)).unwrap_or(None);until.and_then(|s|epoch(&s)).map(|t|t-now).filter(|left|(0..=MAX_LOCK_S).contains(left)).unwrap_or(0)}
fn record(conn:&Connection,key:&str,now:i64)->Result<()>{
    let old:Option<(i64,String,String)>=conn.query_row("SELECT failures,first_at,last_at FROM login_attempts WHERE ip=?",[key],|r|Ok((r.get(0)?,r.get(1)?,r.get(2)?))).ok();
    let quiet=if key==ALL{ALL_QUIET_S}else{3600};
    let fresh=old.as_ref().is_none_or(|r|now-epoch(&r.2).unwrap_or(0)>quiet);
    let failures=if fresh{1}else{old.as_ref().map_or(0,|r|r.0).saturating_add(1)};let first=if fresh{stamp(now)?}else{old.map(|r|r.1).unwrap_or_default()};
    let delay=if key==ALL{(failures>=ALL_FAILURES).then_some(ALL_GAP_S)}else{(failures>=5).then(||30i64.saturating_mul(2i64.saturating_pow((failures-5).min(30)as u32)).min(MAX_LOCK_S))};
    let locked=delay.map(|d|stamp(now+d)).transpose()?;
    conn.execute("INSERT INTO login_attempts(ip,failures,first_at,last_at,locked_until) VALUES(?,?,?,?,?) ON CONFLICT(ip) DO UPDATE SET failures=excluded.failures,first_at=excluded.first_at,last_at=excluded.last_at,locked_until=excluded.locked_until",params![key,failures,first,stamp(now)?,locked]).map_err(|e|e.to_string())?;Ok(())
}
/// Seconds before a password attempt from `ip` may be checked under its own lock only. Used for a
/// browser that carries a valid known-device cookie, which skips the install-wide gap.
pub fn address_wait_at(conn:&Connection,ip:&str,now:i64)->i64{wait(conn,ip,now)}
pub fn address_wait(conn:&Connection,ip:&str)->i64{address_wait_at(conn,ip,seconds())}
/// Seconds before a password attempt from `ip` may be checked: the longer of its own lock and the install-wide gap.
pub fn retry_at(conn:&Connection,ip:&str,now:i64)->i64{wait(conn,ip,now).max(wait(conn,ALL,now))}
pub fn retry(conn:&Connection,ip:&str)->Result<i64>{Ok(retry_at(conn,ip,seconds()))}
/// Count a wrong password against `ip` and against the whole install; returns the wait that now applies.
pub fn fail_at(conn:&Connection,ip:&str,now:i64)->Result<i64>{record(conn,ip,now)?;record(conn,ALL,now)?;Ok(retry_at(conn,ip,now))}
pub fn fail(conn:&Connection,ip:&str)->Result<i64>{fail_at(conn,ip,seconds())}
pub fn clear(conn:&Connection,ip:&str)->Result<()>{if ip==ALL{return Ok(());}conn.execute("DELETE FROM login_attempts WHERE ip=?",[ip]).map(|_|()).map_err(|e|e.to_string())}
/// Drop lockout rows that have been quiet for a day and are not locked.
pub fn prune_at(conn:&Connection,now:i64)->Result<usize>{
    let rows:Vec<(String,String,Option<String>)>={let mut st=conn.prepare("SELECT ip,last_at,locked_until FROM login_attempts").map_err(|e|e.to_string())?;st.query_map([],|r|Ok((r.get(0)?,r.get(1)?,r.get(2)?))).map_err(|e|e.to_string())?.filter_map(std::result::Result::ok).collect()};
    let mut gone=0;
    for (ip,last,until) in rows{let quiet=epoch(&last).is_none_or(|t|now-t>86400);let locked=until.and_then(|u|epoch(&u)).is_some_and(|t|t>now);if quiet&&!locked{gone+=conn.execute("DELETE FROM login_attempts WHERE ip=?",[ip]).map_err(|e|e.to_string())?;}}
    Ok(gone)
}
pub fn prune(conn:&Connection)->Result<usize>{prune_at(conn,seconds())}

#[cfg(test)]
mod tests {
    use super::*;

    fn store()->Connection{let c=Connection::open_in_memory().unwrap();c.execute_batch("CREATE TABLE login_attempts(ip TEXT PRIMARY KEY, failures INTEGER NOT NULL DEFAULT 0, first_at TEXT NOT NULL, last_at TEXT NOT NULL, locked_until TEXT);").unwrap();c}
    fn hash_with(password:&str,n:u64,salt:&[u8],len:usize)->String{let mut raw=vec![0;len];assert!(derive(password,salt,n,8,1,&mut raw));format!("scrypt${n}$8$1${}${}",STANDARD.encode(salt),STANDARD.encode(raw))}

    #[test]
    fn new_hashes_use_the_current_cost_and_verify(){
        let v=verifier("correct horse").unwrap();
        assert!(v.starts_with("scrypt$131072$8$1$"),"{v}");
        assert!(check("correct horse",&v));
        assert!(!check("correct horsE",&v));
    }

    #[test]
    fn older_cost_hashes_still_verify(){
        let v=hash_with("synthetic owner password",16384,b"synthetic-salt!!x",32);
        assert!(parse(&v).is_ok());
        assert!(check("synthetic owner password",&v));
    }

    #[test]
    fn weak_or_short_supplied_hashes_are_refused(){
        let cheap=hash_with("pw",4096,b"0123456789abcdef",32);
        assert!(parse(&cheap).unwrap_err().contains("16384"));
        assert!(!check("pw",&cheap));
        let short=hash_with("pw",16384,b"0123456789abcdef",1);
        assert!(parse(&short).unwrap_err().contains("32 bytes"));
        assert!(!check("pw",&short));
        let salty=hash_with("pw",16384,b"tiny",32);
        assert!(parse(&salty).unwrap_err().contains("salt"));
        assert!(parse("scrypt$1048576$16$1$MDEyMzQ1Njc4OWFiY2RlZg==$AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=").unwrap_err().contains("memory"));
    }

    #[test]
    fn a_lock_saved_while_the_clock_was_a_year_ahead_does_not_keep_the_owner_out(){
        let c=store();let t=1_900_000_000;let year=365*86400;
        for _ in 0..12{fail_at(&c,"192.0.2.1",t+year).unwrap();}
        assert_eq!(retry_at(&c,"192.0.2.1",t+year),MAX_LOCK_S);
        assert_eq!(retry_at(&c,"192.0.2.1",t),0);
        assert!(fail_at(&c,"192.0.2.1",t).unwrap()>0,"the next wrong password locks again");
    }

    #[test]
    fn per_address_lock_starts_at_the_fifth_failure(){
        let c=store();let t=1_900_000_000;
        for i in 0..4{assert_eq!(fail_at(&c,"192.0.2.1",t+i).unwrap(),0);}
        assert_eq!(fail_at(&c,"192.0.2.1",t+4).unwrap(),30);
        assert_eq!(retry_at(&c,"192.0.2.2",t+4),0,"another address is not locked yet");
        clear(&c,"192.0.2.1").unwrap();
        assert_eq!(retry_at(&c,"192.0.2.1",t+5),0);
    }

    #[test]
    fn many_addresses_trip_the_install_wide_gap(){
        let c=store();let t=1_900_000_000;
        for i in 0..ALL_FAILURES-1{assert_eq!(fail_at(&c,&format!("198.51.100.{i}"),t).unwrap(),0);}
        assert_eq!(retry_at(&c,"203.0.113.9",t),0);
        assert_eq!(fail_at(&c,"198.51.100.250",t).unwrap(),ALL_GAP_S);
        assert_eq!(retry_at(&c,"203.0.113.9",t),ALL_GAP_S,"a fresh address waits too");
        assert_eq!(retry_at(&c,"203.0.113.9",t+ALL_GAP_S),0,"one attempt per gap");
        clear(&c,"203.0.113.9").unwrap();clear(&c,ALL).unwrap();
        assert_eq!(fail_at(&c,"203.0.113.9",t+ALL_GAP_S).unwrap(),ALL_GAP_S,"still counting while the attack continues");
        assert_eq!(fail_at(&c,"203.0.113.10",t+ALL_GAP_S+ALL_QUIET_S+1).unwrap(),0,"a quiet ten minutes resets the count");
    }

    #[test]
    fn a_known_browser_skips_only_the_install_wide_gap(){
        let c=store();let t=1_900_000_000;
        for i in 0..ALL_FAILURES{fail_at(&c,&format!("198.51.100.{i}"),t).unwrap();}
        assert_eq!(retry_at(&c,"203.0.113.9",t),ALL_GAP_S,"an unknown browser waits during the flood");
        assert_eq!(address_wait_at(&c,"203.0.113.9",t),0,"a known browser from a clean address does not");
        for i in 0..4{fail_at(&c,"203.0.113.9",t+i).unwrap();}
        assert_eq!(address_wait_at(&c,"203.0.113.9",t+4),0);
        fail_at(&c,"203.0.113.9",t+4).unwrap();
        assert_eq!(address_wait_at(&c,"203.0.113.9",t+4),30,"its own address's lock still applies");
    }

    #[test]
    fn prune_drops_rows_quiet_for_a_day(){
        let c=store();let t=1_900_000_000;
        fail_at(&c,"192.0.2.1",t).unwrap();
        for i in 0..5{fail_at(&c,"192.0.2.2",t+i).unwrap();}
        fail_at(&c,"192.0.2.3",t+86000).unwrap();
        assert_eq!(prune_at(&c,t+30).unwrap(),0,"nothing is a day old yet");
        assert_eq!(prune_at(&c,t+86500).unwrap(),2,"the two quiet addresses go");
        let left:Vec<String>=c.prepare("SELECT ip FROM login_attempts ORDER BY ip").unwrap().query_map([],|r|r.get(0)).unwrap().map(|r|r.unwrap()).collect();
        assert_eq!(left,vec!["*","192.0.2.3"]);
    }
}

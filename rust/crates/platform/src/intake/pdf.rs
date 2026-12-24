use super::catalog::{Error, Result, error, pdf_pages};
use flate2::read::ZlibDecoder;
use regex::Regex;
use std::io::Read;
const INPUT: usize = 25 * 1024 * 1024;
const OUTPUT: usize = 200 * 1024;
const STREAM: usize = 2 * 1024 * 1024;
const INFLATED: usize = 10 * 1024 * 1024;
const MARKERS: usize = 20_000;
fn limit(message: impl Into<String>) -> Error {
    error("OcrLimit", message)
}
fn find(data: &[u8], needle: &[u8], start: usize) -> Option<usize> {
    data.get(start..)?
        .windows(needle.len())
        .position(|s| s == needle)
        .map(|p| start + p)
}
fn dict_before(data: &[u8], at: usize) -> &[u8] {
    let lower = at.saturating_sub(4096);
    let mut pos = at;
    while pos > lower && data[pos - 1].is_ascii_whitespace() {
        pos -= 1;
    }
    if pos < lower + 2 || &data[pos - 2..pos] != b">>" {
        return &[];
    }
    pos -= 2;
    let mut depth = 1;
    while pos >= lower + 2 {
        match &data[pos - 2..pos] {
            b">>" => {
                depth += 1;
                pos -= 2;
            }
            b"<<" => {
                depth -= 1;
                pos -= 2;
                if depth == 0 {
                    return &data[pos..at];
                }
            }
            _ => pos -= 1,
        }
    }
    &[]
}
fn streams(data: &[u8]) -> Result<Vec<Vec<u8>>> {
    let mut out = vec![];
    let (mut pos, mut inflated, mut count, mut markers) = (0, 0, 0, 0);
    while let Some(found) = find(data, b"stream", pos) {
        pos = found + 6;
        // Each marker can cost a 4 KB backward scan; cap them so a crafted file can't burn CPU.
        markers += 1;
        if markers > MARKERS {
            return Err(limit(format!("OCR: the PDF has more than {MARKERS} stream markers")));
        }
        if found >= 3 && &data[found - 3..found] == b"end" {
            continue;
        }
        let head = dict_before(data, found);
        if head.is_empty() {
            continue;
        }
        let mut start = found + 6;
        if data.get(start..start + 2) == Some(b"\r\n") {
            start += 2;
        } else if data.get(start) == Some(&b'\n') {
            start += 1;
        }
        let Some(end) = find(data, b"endstream", start) else {
            break;
        };
        let mut body = &data[start..end];
        if body.ends_with(b"\r\n") {
            body = &body[..body.len() - 2];
        } else if body.ends_with(b"\n") {
            body = &body[..body.len() - 1];
        }
        pos = end + 9;
        count += 1;
        if count > 2000 {
            return Err(limit("OCR: the PDF has more than 2000 streams"));
        }
        if find(head, b"/Filter", 0).is_some() {
            if find(head, b"/FlateDecode", 0).is_none() {
                continue;
            }
            let room = INFLATED - inflated;
            let cap = STREAM.min(room);
            let mut bytes = vec![];
            if ZlibDecoder::new(body)
                .take((cap + 1) as u64)
                .read_to_end(&mut bytes)
                .is_err()
            {
                continue;
            }
            if bytes.len() > cap {
                return Err(limit(if cap == STREAM {
                    format!("OCR: a PDF stream inflates past the {STREAM} byte limit")
                } else {
                    format!("OCR: the PDF inflates past the {INFLATED} byte limit")
                }));
            }
            inflated += bytes.len();
            out.push(bytes);
        } else {
            out.push(body.to_vec());
        }
    }
    Ok(out)
}
fn unescape(raw: &str) -> String {
    let mut out = String::new();
    let mut chars = raw.chars().peekable();
    while let Some(c) = chars.next() {
        if c != '\\' {
            out.push(c);
            continue;
        }
        let Some(c) = chars.next() else {
            break;
        };
        if ('0'..='7').contains(&c) {
            let mut n = c.to_digit(8).unwrap();
            for _ in 0..2 {
                if let Some(c) = chars.peek().copied().filter(|c| ('0'..='7').contains(c)) {
                    n = n * 8 + c.to_digit(8).unwrap();
                    chars.next();
                } else {
                    break;
                }
            }
            if let Some(c) = char::from_u32(n) {
                out.push(c);
            }
            continue;
        }
        if c == '\n' {
            continue;
        }
        out.push(match c {
            'n' => '\n',
            'r' => '\r',
            't' => '\t',
            'b' => '\x08',
            'f' => '\x0c',
            _ => c,
        });
    }
    out
}
fn string(token: &str) -> String {
    if token.starts_with('(') {
        return unescape(&token[1..token.len() - 1]);
    }
    let mut hex = token[1..token.len() - 1]
        .chars()
        .filter(|c| !c.is_whitespace())
        .collect::<String>();
    if hex.len() % 2 != 0 {
        hex.push('0');
    }
    hex.as_bytes()
        .chunks(2)
        .filter_map(|b| {
            u8::from_str_radix(std::str::from_utf8(b).ok()?, 16)
                .ok()
                .map(char::from)
        })
        .collect()
}
fn word(c: char) -> bool {
    c.is_alphanumeric() || c == '_'
}
fn find_word(text: &str, needle: &str, mut start: usize) -> Option<usize> {
    while let Some(p) = text.get(start..)?.find(needle) {
        let p = start + p;
        let end = p + needle.len();
        if text[..p].chars().next_back().is_none_or(|c| !word(c))
            && text[end..].chars().next().is_none_or(|c| !word(c))
        {
            return Some(p);
        }
        start = p + 1;
    }
    None
}
fn flush(current: &mut String, lines: &mut Vec<String>) {
    if !current.trim().is_empty() {
        let mut begin = 0;
        let mut chars = current.char_indices().peekable();
        while let Some((at, ch)) = chars.next() {
            if [
                '\n', '\r', '\x0b', '\x0c', '\x1c', '\x1d', '\x1e', '\u{85}', '\u{2028}',
                '\u{2029}',
            ]
            .contains(&ch)
            {
                lines.push(current[begin..at].to_string());
                begin = at + ch.len_utf8();
                if ch == '\r' && chars.peek().is_some_and(|(_, ch)| *ch == '\n') {
                    begin = chars.next().unwrap().0 + 1;
                }
            }
        }
        if begin < current.len() {
            lines.push(current[begin..].to_string());
        }
    }
    current.clear();
}
pub fn text(data: &[u8], max_pages: usize) -> Result<Vec<String>> {
    if data.len() > INPUT {
        return Err(limit(format!("OCR: the PDF is larger than {}", crate::size_text(INPUT as u64, false))));
    }
    if !data.starts_with(b"%PDF-") {
        return Err(error("OcrError", "OCR: the file is not a PDF"));
    }
    let mut pages = pdf_pages(data);
    let page_limit = |pages| {
        limit(format!(
            "OCR: the PDF has {pages} pages; the limit is {max_pages}"
        ))
    };
    if pages > max_pages {
        return Err(page_limit(pages));
    }
    let tokens =
        Regex::new(r"(?s)\((?:\\.|[^\\()])*\)|<[0-9A-Fa-f\s]+>|T\*|Td|TD|Tj|TJ|\[|\]").unwrap();
    let op = Regex::new(r"T[jJ]").unwrap();
    let mut lines = vec![];
    let (mut used, mut operations) = (0, 0);
    for stream in streams(data)? {
        pages += pdf_pages(&stream);
        if pages > max_pages {
            return Err(page_limit(pages));
        }
        let text = stream.iter().map(|&c| char::from(c)).collect::<String>();
        operations += op
            .find_iter(&text)
            .filter(|m| {
                text[..m.start()]
                    .chars()
                    .next_back()
                    .is_none_or(|c| !c.is_ascii_alphabetic())
                    && text[m.end()..]
                        .chars()
                        .next()
                        .is_none_or(|c| !c.is_ascii_alphabetic())
            })
            .count();
        if operations > 200_000 {
            return Err(limit("OCR: the PDF has more than 200000 text operations"));
        }
        let mut pos = 0;
        while let Some(start) = find_word(&text, "BT", pos) {
            let Some(end) = find_word(&text, "ET", start + 2) else {
                break;
            };
            let mut block_lines = vec![];
            let mut current = String::new();
            for token in tokens.find_iter(&text[start + 2..end]).map(|m| m.as_str()) {
                match token {
                    "[" | "]" | "Tj" | "TJ" => {}
                    "T*" | "Td" | "TD" => flush(&mut current, &mut block_lines),
                    _ => current.push_str(&string(token)),
                }
            }
            flush(&mut current, &mut block_lines);
            for line in block_lines {
                used += line.chars().count() + 1;
                if used > OUTPUT {
                    return Err(limit(format!(
                        "OCR: the PDF text is larger than {}", crate::size_text(OUTPUT as u64, false)
                    )));
                }
                lines.push(line);
            }
            pos = end + 2;
        }
    }
    Ok(lines)
}

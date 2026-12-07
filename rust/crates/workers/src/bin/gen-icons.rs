
use flate2::{Compression, Crc, write::ZlibEncoder};
use std::io::Write;
use std::path::PathBuf;

type Rgb = [u8; 3];
// Plainbook's "Equals" mark: a lime bar over a white bar on an ink tile (Work/Brand logos-2026-12, P2-B).
const INK: Rgb = [17, 17, 17];
const LIME: Rgb = [198, 240, 92];
const WHITE: Rgb = [255, 255, 255];

fn chunk(out: &mut Vec<u8>, typ: &[u8], data: &[u8]) {
    out.extend((data.len() as u32).to_be_bytes());
    let mut crc = Crc::new();
    crc.update(typ);
    crc.update(data);
    out.extend(typ);
    out.extend(data);
    out.extend(crc.sum().to_be_bytes());
}

fn png(size: usize, px: &[Rgb]) -> std::io::Result<Vec<u8>> {
    let mut raw = Vec::with_capacity(size * (size * 3 + 1));
    for row in px.chunks(size) {
        raw.push(0);
        raw.extend(row.iter().flatten());
    }
    let mut z = ZlibEncoder::new(Vec::new(), Compression::new(9));
    z.write_all(&raw)?;
    let mut ihdr = Vec::new();
    ihdr.extend((size as u32).to_be_bytes());
    ihdr.extend((size as u32).to_be_bytes());
    ihdr.extend([8, 2, 0, 0, 0]);
    let mut out = b"\x89PNG\r\n\x1a\n".to_vec();
    chunk(&mut out, b"IHDR", &ihdr);
    chunk(&mut out, b"IDAT", &z.finish()?);
    chunk(&mut out, b"IEND", b"");
    Ok(out)
}

/// Whether (x, y) lies in a rounded bar spanning x0..x1, y0..y1 with corner radius r (all in tile units of 100).
fn in_bar(x: f64, y: f64, (x0, y0, x1, y1): (f64, f64, f64, f64), r: f64) -> bool {
    let dx = (x0 + r - x).max(0.0).max(x - (x1 - r));
    let dy = (y0 + r - y).max(0.0).max(y - (y1 - r));
    x >= x0 && x <= x1 && y >= y0 && y <= y1 && dx * dx + dy * dy <= r * r
}

/// A full-bleed square icon (platforms round or mask the corners themselves); the bars sit inside the maskable safe zone.
fn icon(size: usize) -> std::io::Result<Vec<u8>> {
    const SS: usize = 4; // supersampling per axis, for smooth edges
    let bars = [((24.0, 33.0, 76.0, 46.0), LIME), ((24.0, 54.0, 76.0, 67.0), WHITE)];
    let mut px = vec![INK; size * size];
    for (i, p) in px.iter_mut().enumerate() {
        let (cx, cy) = (i % size, i / size);
        let mut acc = [0u32; 3];
        for sy in 0..SS {
            for sx in 0..SS {
                let x = (cx as f64 + (sx as f64 + 0.5) / SS as f64) * 100.0 / size as f64;
                let y = (cy as f64 + (sy as f64 + 0.5) / SS as f64) * 100.0 / size as f64;
                let c = bars.iter().find(|(b, _)| in_bar(x, y, *b, 6.5)).map_or(INK, |(_, c)| *c);
                for (a, v) in acc.iter_mut().zip(c) { *a += v as u32; }
            }
        }
        *p = acc.map(|v| (v / (SS * SS) as u32) as u8);
    }
    png(size, &px)
}

fn main() -> std::io::Result<()> {
    let out = PathBuf::from(std::env::args().nth(1).unwrap_or_else(|| "moneyhub_oss/static".into()));
    for s in [192, 512] {
        std::fs::write(out.join(format!("icon-{s}.png")), icon(s)?)?;
    }
    std::fs::write(out.join("apple-touch-icon.png"), icon(180)?)?;
    println!("wrote icon-192.png icon-512.png apple-touch-icon.png");
    Ok(())
}

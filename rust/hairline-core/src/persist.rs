//! 索引持久化：单文件二进制，warm start 秒级。
//!
//! 格式 HLID v1：
//!   magic(4)="HLID" ver(u8) mode(u8)
//!   roots: n(u32) + [len(u16) + utf8]*
//!   n(u32) name_blob_len(u64) name_blob
//!   lower_blob（与 name_blob 等长，不单独存长度）
//!   off(u32*n) nlen(u16*n) parent(i32*n) flags(u8*n) size(i64*n) mtime(i64*n) drive(u8*n)
//!
//! 任何校验失败都返回 Err，调用方据此回退重建。

use std::fs::File;
use std::io::{BufReader, BufWriter, Read, Write};
use std::path::Path;

use crate::Index;

const MAGIC: &[u8; 4] = b"HLID";
const VERSION: u8 = 1;

fn wr<W: Write>(w: &mut W, bytes: &[u8]) -> std::io::Result<()> {
    w.write_all(bytes)
}

fn wr_u32s<W: Write>(w: &mut W, v: &[u32]) -> std::io::Result<()> {
    let mut tmp = Vec::with_capacity(v.len() * 4);
    for x in v {
        tmp.extend_from_slice(&x.to_le_bytes());
    }
    w.write_all(&tmp)
}

fn wr_u16s<W: Write>(w: &mut W, v: &[u16]) -> std::io::Result<()> {
    let mut tmp = Vec::with_capacity(v.len() * 2);
    for x in v {
        tmp.extend_from_slice(&x.to_le_bytes());
    }
    w.write_all(&tmp)
}

fn wr_i32s<W: Write>(w: &mut W, v: &[i32]) -> std::io::Result<()> {
    let mut tmp = Vec::with_capacity(v.len() * 4);
    for x in v {
        tmp.extend_from_slice(&x.to_le_bytes());
    }
    w.write_all(&tmp)
}

fn wr_i64s<W: Write>(w: &mut W, v: &[i64]) -> std::io::Result<()> {
    let mut tmp = Vec::with_capacity(v.len() * 8);
    for x in v {
        tmp.extend_from_slice(&x.to_le_bytes());
    }
    w.write_all(&tmp)
}

pub fn save(index: &Index, path: &Path) -> std::io::Result<u64> {
    let tmp = path.with_extension("tmp");
    let mut w = BufWriter::new(File::create(&tmp)?);
    wr(&mut w, MAGIC)?;
    wr(&mut w, &[VERSION, index.mode])?;

    let roots = index.roots();
    wr(&mut w, &(roots.len() as u32).to_le_bytes())?;
    for r in roots {
        let b = r.as_bytes();
        wr(&mut w, &(b.len() as u16).to_le_bytes())?;
        wr(&mut w, b)?;
    }

    let (names, lower, off, nlen, parent, flags, size, mtime, drive) = index.parts();
    // n = 条目数；blob 长度单独记（两者不同，曾混用导致 load 校验失败）
    wr(&mut w, &(off.len() as u32).to_le_bytes())?;
    wr(&mut w, &(names.len() as u64).to_le_bytes())?;
    wr(&mut w, names)?;
    wr(&mut w, lower)?;
    wr_u32s(&mut w, off)?;
    wr_u16s(&mut w, nlen)?;
    wr_i32s(&mut w, parent)?;
    wr(&mut w, flags)?;
    wr_i64s(&mut w, size)?;
    wr_i64s(&mut w, mtime)?;
    wr(&mut w, drive)?;
    w.flush()?;
    drop(w);
    std::fs::rename(&tmp, path)?;
    Ok(std::fs::metadata(path)?.len())
}

pub fn load(path: &Path) -> Result<Index, String> {
    let mut r = BufReader::new(File::open(path).map_err(|e| e.to_string())?);
    let mut magic = [0u8; 4];
    r.read_exact(&mut magic).map_err(|e| e.to_string())?;
    if &magic != MAGIC {
        return Err("magic 不符".into());
    }
    let mut hdr = [0u8; 2];
    r.read_exact(&mut hdr).map_err(|e| e.to_string())?;
    if hdr[0] != VERSION {
        return Err(format!("版本不支持: {}", hdr[0]));
    }
    let mode = hdr[1];

    fn read_u32<R: Read>(r: &mut R) -> Result<u32, String> {
        let mut b = [0u8; 4];
        r.read_exact(&mut b).map_err(|e| e.to_string())?;
        Ok(u32::from_le_bytes(b))
    }
    fn read_u16<R: Read>(r: &mut R) -> Result<u16, String> {
        let mut b = [0u8; 2];
        r.read_exact(&mut b).map_err(|e| e.to_string())?;
        Ok(u16::from_le_bytes(b))
    }

    let nroots = read_u32(&mut r)? as usize;
    let mut roots = Vec::with_capacity(nroots);
    for _ in 0..nroots {
        let l = read_u16(&mut r)? as usize;
        let mut b = vec![0u8; l];
        r.read_exact(&mut b).map_err(|e| e.to_string())?;
        roots.push(String::from_utf8(b).map_err(|e| e.to_string())?);
    }

    let n = read_u32(&mut r)? as usize;
    let mut bl = [0u8; 8];
    r.read_exact(&mut bl).map_err(|e| e.to_string())?;
    let name_len = u64::from_le_bytes(bl) as usize;

    let mut names = vec![0u8; name_len];
    r.read_exact(&mut names).map_err(|e| e.to_string())?;
    let mut lower = vec![0u8; name_len];
    r.read_exact(&mut lower).map_err(|e| e.to_string())?;

    let mut off = vec![0u32; n];
    {
        let mut raw = vec![0u8; n * 4];
        r.read_exact(&mut raw).map_err(|e| e.to_string())?;
        for (i, c) in raw.chunks_exact(4).enumerate() {
            off[i] = u32::from_le_bytes([c[0], c[1], c[2], c[3]]);
        }
    }
    let mut nlen = vec![0u16; n];
    {
        let mut raw = vec![0u8; n * 2];
        r.read_exact(&mut raw).map_err(|e| e.to_string())?;
        for (i, c) in raw.chunks_exact(2).enumerate() {
            nlen[i] = u16::from_le_bytes([c[0], c[1]]);
        }
    }
    let mut parent = vec![0i32; n];
    {
        let mut raw = vec![0u8; n * 4];
        r.read_exact(&mut raw).map_err(|e| e.to_string())?;
        for (i, c) in raw.chunks_exact(4).enumerate() {
            parent[i] = i32::from_le_bytes([c[0], c[1], c[2], c[3]]);
        }
    }
    let mut flags = vec![0u8; n];
    r.read_exact(&mut flags).map_err(|e| e.to_string())?;
    let mut size = vec![0i64; n];
    {
        let mut raw = vec![0u8; n * 8];
        r.read_exact(&mut raw).map_err(|e| e.to_string())?;
        for (i, c) in raw.chunks_exact(8).enumerate() {
            size[i] = i64::from_le_bytes([c[0], c[1], c[2], c[3], c[4], c[5], c[6], c[7]]);
        }
    }
    let mut mtime = vec![0i64; n];
    {
        let mut raw = vec![0u8; n * 8];
        r.read_exact(&mut raw).map_err(|e| e.to_string())?;
        for (i, c) in raw.chunks_exact(8).enumerate() {
            mtime[i] = i64::from_le_bytes([c[0], c[1], c[2], c[3], c[4], c[5], c[6], c[7]]);
        }
    }
    let mut drive = vec![0u8; n];
    r.read_exact(&mut drive).map_err(|e| e.to_string())?;

    Index::from_parts(
        names, lower, off, nlen, parent, flags, size, mtime, drive, roots, mode,
    )
}

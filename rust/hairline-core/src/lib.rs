//! Hairline search core.
//!
//! 设计约束（为后续阶段预留，见项目文档）：
//! 1. **零 Python 依赖**：本 crate 不出现任何 pyo3 类型；A 阶段的 Python 绑定在
//!    `hairline-py` 里只做类型转换。
//! 2. **边界类型即协议**：`Query` / `SearchResult` / `Hit` 都是普通 serde 结构，
//!    B 阶段可直接序列化走 IPC，C 阶段可在进程内直接调用。
//! 3. **状态收进单一 owner**：对外只暴露 `&Index` / `&mut Index`，
//!    并发由调用方用 RwLock 包裹，B 的多客户端无需重构内核。
//!
//! 内存布局：名字与「小写名字」各一份连续 blob，共享同一份 offset/length 表
//! （小写化采用 ASCII-only 变换，保证字节长度不变）。路径不落库，
//! 需要时沿父链重建到可复用缓冲区——这是相对旧 Python 实现省下 1.5GB 的关键。

use std::collections::{HashMap, HashSet};
use std::sync::OnceLock;
use std::time::Instant;

use memchr::memmem;
use regex::RegexBuilder;
use serde::{Deserialize, Serialize};

mod persist;
pub use persist::{load, save};

mod scan;
pub use scan::{enable_volume_privileges, is_admin, ready_drives, scan_mft, scan_traversal};

mod watch;
pub use watch::{start_watch, Watcher};

pub const FLAG_DIR: u8 = 1;
pub const FLAG_TOMB: u8 = 2;

const MAX_NAME_BYTES: usize = 60000;

fn default_sort() -> String {
    "name-asc".to_string()
}

fn default_limit() -> usize {
    1000
}

/// 阶段埋点（HL_DEBUG=1 时输出到 stderr，用于定位崩溃/超时）。
macro_rules! stage {
    ($($t:tt)*) => {
        if std::env::var_os("HL_DEBUG").is_some() {
            eprintln!("[hl] {}", format!($($t)*));
        }
    };
}

/// 查询描述（B 阶段的 IPC 请求体就是它）。
#[derive(Debug, Clone, Default, Deserialize)]
pub struct Query {
    #[serde(default)]
    pub text: String,
    #[serde(default)]
    pub refine: String,
    #[serde(default)]
    pub drives: Option<Vec<String>>,
    #[serde(default)]
    pub exts: Option<Vec<String>>,
    #[serde(default)]
    pub files_only: bool,
    #[serde(default)]
    pub match_case: bool,
    #[serde(default)]
    pub match_path: bool,
    #[serde(default)]
    pub whole_word: bool,
    #[serde(default)]
    pub regex: bool,
    #[serde(default = "default_sort")]
    pub sort: String,
    #[serde(default)]
    pub offset: usize,
    #[serde(default = "default_limit")]
    pub limit: usize,
}

/// 单条命中。
#[derive(Debug, Clone, Serialize)]
pub struct Hit {
    pub index: u32,
    pub name: String,
    pub path: String,
    pub full_path: String,
    pub is_folder: bool,
    pub extension: Option<String>,
    pub size: Option<i64>,
    pub date_modified: Option<i64>,
}

/// 查询结果。
#[derive(Debug, Clone, Serialize)]
pub struct SearchResult {
    pub total: usize,
    pub hits: Vec<Hit>,
    pub elapsed_ms: f64,
}

#[inline]
fn is_word_byte(b: u8) -> bool {
    b.is_ascii_alphanumeric() || b == b'_' || b >= 0x80
}

/// ASCII-only 小写化：保证字节长度不变，从而与原名共享 offset 表。
#[inline]
fn ascii_lower_in_place(buf: &mut [u8]) {
    for b in buf.iter_mut() {
        if b.is_ascii_uppercase() {
            *b += 32;
        }
    }
}

/// 索引统计（供 Python 侧上报）。
#[derive(Debug, Clone, Serialize)]
pub struct Stats {
    pub entries: usize,
    pub name_blob_bytes: usize,
    pub lower_blob_bytes: usize,
    pub arrays_bytes: usize,
    pub total_bytes: usize,
    pub roots: Vec<String>,
    pub mode: u8,
}

pub struct Index {
    name_blob: Vec<u8>,
    lower_blob: Vec<u8>,
    off: Vec<u32>,
    nlen: Vec<u16>,
    parent: Vec<i32>,
    flags: Vec<u8>,
    size: Vec<i64>,
    mtime: Vec<i64>,
    drive: Vec<u8>,
    pub roots: Vec<String>,
    pub mode: u8,
    /// 惰性倒排：后缀 → 条目下标（升序）。首次后缀过滤查询时构建。
    ext_post: OnceLock<HashMap<String, Vec<u32>>>,
    /// 惰性倒排：盘符 → 条目下标（升序）。
    drive_post: OnceLock<HashMap<u8, Vec<u32>>>,
}

impl Default for Index {
    fn default() -> Self {
        Self::new()
    }
}

impl Index {
    pub fn new() -> Self {
        Index {
            name_blob: Vec::new(),
            lower_blob: Vec::new(),
            off: Vec::new(),
            nlen: Vec::new(),
            parent: Vec::new(),
            flags: Vec::new(),
            size: Vec::new(),
            mtime: Vec::new(),
            drive: Vec::new(),
            roots: Vec::new(),
            mode: 0,
            ext_post: OnceLock::new(),
            drive_post: OnceLock::new(),
        }
    }

    fn ext_index(&self) -> &HashMap<String, Vec<u32>> {
        self.ext_post.get_or_init(|| {
            let mut m: HashMap<String, Vec<u32>> = HashMap::new();
            for i in 0..self.len() as u32 {
                if self.is_dir(i) || self.is_tomb(i) {
                    continue;
                }
                let name = self.lower_bytes(i);
                if let Some(p) = name.iter().rposition(|&b| b == b'.') {
                    if p + 1 < name.len() {
                        if let Ok(ext) = std::str::from_utf8(&name[p + 1..]) {
                            m.entry(ext.to_string()).or_default().push(i);
                        }
                    }
                }
            }
            m
        })
    }

    fn drive_index(&self) -> &HashMap<u8, Vec<u32>> {
        self.drive_post.get_or_init(|| {
            let mut m: HashMap<u8, Vec<u32>> = HashMap::new();
            for i in 0..self.len() as u32 {
                if self.is_tomb(i) {
                    continue;
                }
                m.entry(self.drive[i as usize]).or_default().push(i);
            }
            m
        })
    }

    /// 用倒排构造候选（无关键词时的快速路径），返回升序去重。
    fn posting_candidates(&self, exts: &Option<HashSet<String>>, drives: &Option<HashSet<u8>>) -> Option<Vec<u32>> {
        if let Some(ex) = exts {
            if ex.len() <= 8 {
                let idx = self.ext_index();
                let mut all: Vec<u32> = Vec::new();
                for e in ex {
                    if let Some(v) = idx.get(e.as_str()) {
                        all.extend_from_slice(v);
                    }
                }
                all.sort_unstable();
                all.dedup();
                return Some(all);
            }
        }
        if let Some(d) = drives {
            if d.len() <= 8 {
                let idx = self.drive_index();
                let mut all: Vec<u32> = Vec::new();
                for k in d {
                    if let Some(v) = idx.get(k) {
                        all.extend_from_slice(v);
                    }
                }
                all.sort_unstable();
                all.dedup();
                return Some(all);
            }
        }
        None
    }

    #[inline]
    pub fn len(&self) -> usize {
        self.off.len()
    }

    #[inline]
    pub fn is_empty(&self) -> bool {
        self.off.is_empty()
    }

    #[inline]
    fn name_bytes(&self, i: u32) -> &[u8] {
        let o = self.off[i as usize] as usize;
        let l = self.nlen[i as usize] as usize;
        &self.name_blob[o..o + l]
    }

    #[inline]
    fn lower_bytes(&self, i: u32) -> &[u8] {
        let o = self.off[i as usize] as usize;
        let l = self.nlen[i as usize] as usize;
        &self.lower_blob[o..o + l]
    }

    #[inline]
    pub fn name(&self, i: u32) -> &str {
        std::str::from_utf8(self.name_bytes(i)).unwrap_or("")
    }

    /// 追加条目。返回新条目的下标；名字过长被拒时返回 None。
    pub fn push(
        &mut self,
        name: &str,
        parent: i32,
        is_dir: bool,
        size: i64,
        mtime: i64,
        drive: char,
    ) -> Option<u32> {
        let b = name.as_bytes();
        if b.len() > MAX_NAME_BYTES {
            return None;
        }
        let mut lower = b.to_vec();
        ascii_lower_in_place(&mut lower);
        let idx = self.off.len() as u32;
        self.off.push(self.name_blob.len() as u32);
        self.nlen.push(b.len() as u16);
        self.name_blob.extend_from_slice(b);
        self.lower_blob.extend_from_slice(&lower);
        self.parent.push(parent);
        self.flags.push(if is_dir { FLAG_DIR } else { 0 });
        self.size.push(size);
        self.mtime.push(mtime);
        self.drive.push(drive as u8);
        Some(idx)
    }

    pub fn set_tomb(&mut self, i: u32) {
        self.flags[i as usize] |= FLAG_TOMB;
    }

    /// 合并并行遍历成果：局部下标转全局，`-1` 表示挂到任务指定的父条目。
    pub fn merge_subtrees(
        &mut self,
        tasks: &[(String, u32, char)],
        slots: Vec<Option<Vec<(String, i32, bool, i64, i64)>>>,
    ) {
        for (i, slot) in slots.into_iter().enumerate() {
            let (_, parent_idx, letter) = &tasks[i];
            let entries = match slot {
                Some(e) => e,
                None => continue,
            };
            let base = self.len() as i32;
            for (name, local_parent, is_dir, size, mtime) in entries {
                let p = if local_parent < 0 {
                    *parent_idx as i32
                } else {
                    base + local_parent
                };
                self.push(&name, p, is_dir, size, mtime, *letter);
            }
        }
    }

    /// 改写父下标（MFT 两-pass 父链映射用）。
    pub fn set_parent(&mut self, i: u32, parent: u32) {
        self.parent[i as usize] = parent as i32;
    }

    /// 更新文件大小/修改时间（监控 MODIFIED 事件用）。
    pub fn update_meta(&mut self, i: u32, size: i64, mtime: i64) {
        self.size[i as usize] = size;
        self.mtime[i as usize] = mtime;
    }

    /// 墓碑扩散：父目录被删后，其所有后代一并标记（迭代到稳定，最多 8 层）。
    pub fn tomb_descendants(&mut self) {
        for _ in 0..8 {
            let mut changed = false;
            for i in 0..self.parent.len() {
                let p = self.parent[i];
                if p < 0 {
                    continue;
                }
                let parent_dead = self.flags[p as usize] & FLAG_TOMB != 0;
                if parent_dead && self.flags[i] & FLAG_TOMB == 0 {
                    self.flags[i] |= FLAG_TOMB;
                    changed = true;
                }
            }
            if !changed {
                break;
            }
        }
    }

    #[inline]
    pub fn is_tomb(&self, i: u32) -> bool {
        self.flags[i as usize] & FLAG_TOMB != 0
    }

    #[inline]
    pub fn is_dir(&self, i: u32) -> bool {
        self.flags[i as usize] & FLAG_DIR != 0
    }

    #[inline]
    pub fn parent_of(&self, i: u32) -> i32 {
        self.parent[i as usize]
    }

    pub fn stats(&self) -> Stats {
        let arrays = self.off.len() * 4
            + self.nlen.len() * 2
            + self.parent.len() * 4
            + self.flags.len()
            + self.size.len() * 8
            + self.mtime.len() * 8
            + self.drive.len();
        Stats {
            entries: self.len(),
            name_blob_bytes: self.name_blob.len(),
            lower_blob_bytes: self.lower_blob.len(),
            arrays_bytes: arrays,
            total_bytes: self.name_blob.len() + self.lower_blob.len() + arrays,
            roots: self.roots.clone(),
            mode: self.mode,
        }
    }

    /// 父链重建（根在前）。带深度与边界保护：索引损坏时不会无限增长。
    fn chain_into(&self, i: u32, out: &mut Vec<u32>) {
        out.clear();
        let mut cur = i as i32;
        let mut guard = 0usize;
        while cur >= 0 && (cur as usize) < self.parent.len() && guard < 1024 {
            out.push(cur as u32);
            cur = self.parent[cur as usize];
            guard += 1;
        }
        out.reverse();
    }

    /// 完整路径写入可复用缓冲（无分配）。
    fn full_path_into(&self, i: u32, chain: &mut Vec<u32>, out: &mut Vec<u8>) {
        self.chain_into(i, chain);
        out.clear();
        for (k, &e) in chain.iter().enumerate() {
            let nm = self.name_bytes(e);
            if k > 0 && !matches!(out.last(), Some(&b'\\')) {
                out.push(b'\\');
            }
            out.extend_from_slice(nm);
        }
    }

    pub fn full_path(&self, i: u32) -> String {
        let mut chain = Vec::with_capacity(16);
        let mut out = Vec::with_capacity(256);
        self.full_path_into(i, &mut chain, &mut out);
        String::from_utf8_lossy(&out).into_owned()
    }

    fn parent_path(full: &str) -> String {
        match full.rfind('\\') {
            Some(p) if p > 0 => full[..p].to_string(),
            _ => full.to_string(),
        }
    }

    /// 命中字节偏移 → 条目下标（off 单调递增，二分）。
    #[inline]
    fn entry_at_byte(&self, byte: usize) -> u32 {
        let pos = self.off.partition_point(|&x| (x as usize) <= byte);
        (pos - 1) as u32
    }

    /// 子串候选（可选全词边界校验）。返回升序去重条目下标。
    pub(crate) fn substr_candidates(
        &self,
        needle: &[u8],
        case_sensitive: bool,
        whole_word: bool,
    ) -> Vec<u32> {
        if needle.is_empty() {
            return Vec::new();
        }
        let blob = if case_sensitive {
            &self.name_blob
        } else {
            &self.lower_blob
        };
        let finder = memmem::Finder::new(needle);
        let mut out: Vec<u32> = Vec::new();
        for abs in finder.find_iter(blob) {
            let e = self.entry_at_byte(abs);
            if out.last() == Some(&e) {
                continue;
            }
            if whole_word {
                let base = self.off[e as usize] as usize;
                let rel = abs - base;
                let end = rel + needle.len();
                let len = self.nlen[e as usize] as usize;
                if rel > 0 && is_word_byte(blob[base + rel - 1]) {
                    continue;
                }
                if end < len && is_word_byte(blob[base + end]) {
                    continue;
                }
            }
            out.push(e);
        }
        out
    }

    /// 从正则里提取最长字面量，用于预过滤。
    fn longest_literal(pat: &str) -> String {
        let mut best = String::new();
        let mut cur = String::new();
        let mut chars = pat.chars().peekable();
        while let Some(c) = chars.next() {
            match c {
                '\\' => {
                    if let Some(&n) = chars.peek() {
                        chars.next();
                        if "dDsSwWbBAnZ".contains(n) {
                            cur.clear();
                        } else {
                            cur.push(n);
                            if cur.len() > best.len() {
                                best = cur.clone();
                            }
                        }
                    } else {
                        cur.clear();
                    }
                }
                '^' | '$' | '.' | '*' | '+' | '?' | '[' | ']' | '(' | ')' | '{' | '}' | '|' => {
                    cur.clear()
                }
                _ => {
                    cur.push(c);
                    if cur.len() > best.len() {
                        best = cur.clone();
                    }
                }
            }
        }
        best
    }

    fn build_regex(pat: &str, case_sensitive: bool) -> Result<regex::Regex, String> {
        RegexBuilder::new(pat)
            .case_insensitive(!case_sensitive)
            .multi_line(true)
            .build()
            .map_err(|e| format!("正则编译失败: {e}"))
    }

    fn regex_name_candidates(
        &self,
        pat: &str,
        case_sensitive: bool,
    ) -> Result<Vec<u32>, String> {
        let re = Self::build_regex(pat, case_sensitive)?;
        let lit = Self::longest_literal(pat);
        if lit.len() >= 3 {
            let mut needle = lit.into_bytes();
            if !case_sensitive {
                ascii_lower_in_place(&mut needle);
            }
            let mut out = Vec::new();
            for e in self.substr_candidates(&needle, case_sensitive, false) {
                if re.is_match(self.name(e)) {
                    out.push(e);
                }
            }
            return Ok(out);
        }
        let mut out = Vec::new();
        for i in 0..self.len() as u32 {
            if self.is_tomb(i) {
                continue;
            }
            if re.is_match(self.name(i)) {
                out.push(i);
            }
        }
        Ok(out)
    }

    fn sorted_intersect(a: &[u32], b: &[u32]) -> Vec<u32> {
        let (mut i, mut j) = (0usize, 0usize);
        let mut out = Vec::with_capacity(a.len().min(b.len()));
        while i < a.len() && j < b.len() {
            match a[i].cmp(&b[j]) {
                std::cmp::Ordering::Less => i += 1,
                std::cmp::Ordering::Greater => j += 1,
                std::cmp::Ordering::Equal => {
                    out.push(a[i]);
                    i += 1;
                    j += 1;
                }
            }
        }
        out
    }

    /// 路径匹配的单线程分片扫描（供多线程分块调用；结果保持升序）。
    #[allow(clippy::too_many_arguments)]
    fn scan_path_range(
        &self,
        start: u32,
        end: u32,
        needles: &[Vec<u8>],
        regexes: Option<&[regex::Regex]>,
        q: &Query,
        drives: &Option<HashSet<u8>>,
        exts: &Option<HashSet<String>>,
    ) -> Vec<u32> {
        let mut chain = Vec::with_capacity(16);
        let mut buf: Vec<u8> = Vec::with_capacity(256);
        let mut lbuf: Vec<u8> = Vec::with_capacity(256);
        let mut out = Vec::new();
        for i in start..end {
            if self.is_tomb(i) {
                continue;
            }
            if let Some(d) = drives {
                if !d.contains(&self.drive[i as usize]) {
                    continue;
                }
            }
            if q.files_only && self.is_dir(i) {
                continue;
            }
            if let Some(ex) = exts {
                if !self.matches_ext(i, ex) {
                    continue;
                }
            }
            self.full_path_into(i, &mut chain, &mut buf);
            let hay: &[u8] = if q.match_case {
                &buf
            } else {
                lbuf.clear();
                lbuf.extend_from_slice(&buf);
                ascii_lower_in_place(&mut lbuf);
                &lbuf
            };
            let ok = if let Some(res) = regexes {
                let s = std::str::from_utf8(&buf).unwrap_or("");
                res.iter().all(|re| re.is_match(s))
            } else {
                needles.iter().all(|nd| memmem::find(hay, nd).is_some())
            };
            if ok {
                out.push(i);
            }
        }
        out
    }

    /// 执行查询。
    pub fn search(&self, q: &Query) -> Result<SearchResult, String> {
        let t0 = Instant::now();
        let words: Vec<String> = q
            .text
            .split_whitespace()
            .chain(q.refine.split_whitespace())
            .map(|s| s.to_string())
            .collect();

        // 空列表等价于「不限制」：Python 侧常见 exts=[]/drives=[] 的写法，
        // 若当作 Some(空集合) 会把所有结果过滤掉。
        let exts: Option<HashSet<String>> = q
            .exts
            .as_ref()
            .filter(|v| !v.is_empty())
            .map(|v| v.iter().map(|s| s.to_lowercase()).collect());
        let drives: Option<HashSet<u8>> = q
            .drives
            .as_ref()
            .filter(|v| !v.is_empty())
            .map(|v| {
                v.iter()
                    .filter_map(|s| s.chars().next())
                    .map(|c| c.to_ascii_uppercase() as u8)
                    .collect()
            });

        let mut matched: Vec<u32>;
        stage!(
            "words={:?} exts={:?} drives={:?} match_path={} regex={}",
            words, exts, drives, q.match_path, q.regex
        );

        if q.match_path && !words.is_empty() {
            // 路径匹配：逐条重建路径（内存零增长），在路径上做词/正则判定
            let regexes: Option<Vec<regex::Regex>> = if q.regex {
                let mut v = Vec::with_capacity(words.len());
                for w in &words {
                    v.push(Self::build_regex(w, q.match_case)?);
                }
                Some(v)
            } else {
                None
            };
            let needles: Vec<Vec<u8>> = words
                .iter()
                .map(|w| {
                    let mut b = w.as_bytes().to_vec();
                    if !q.match_case {
                        ascii_lower_in_place(&mut b);
                    }
                    b
                })
                .collect();
            let n = self.len() as u32;
            let nthreads = std::thread::available_parallelism()
                .map(|v| v.get())
                .unwrap_or(4)
                .min(8);
            if nthreads <= 1 || n < 50_000 {
                matched = self.scan_path_range(
                    0, n, &needles, regexes.as_deref(), q, &drives, &exts,
                );
            } else {
                let chunk = n.div_ceil(nthreads as u32);
                let reg_ref = regexes.as_deref();
                let parts: Vec<Vec<u32>> = std::thread::scope(|s| {
                    let mut handles = Vec::with_capacity(nthreads);
                    for t in 0..nthreads as u32 {
                        let start = (t * chunk).min(n);
                        let end = ((t + 1) * chunk).min(n);
                        let needles_ref = &needles;
                        let drives_ref = &drives;
                        let exts_ref = &exts;
                        handles.push(s.spawn(move || {
                            self.scan_path_range(
                                start, end, needles_ref, reg_ref, q, drives_ref, exts_ref,
                            )
                        }));
                    }
                    handles
                        .into_iter()
                        .map(|h| h.join().unwrap_or_default())
                        .collect()
                });
                matched = parts.concat();
            }
        } else if !words.is_empty() {
            let mut acc: Option<Vec<u32>> = None;
            for w in &words {
                let cands = if q.regex {
                    self.regex_name_candidates(w, q.match_case)?
                } else {
                    let mut needle = w.as_bytes().to_vec();
                    if !q.match_case {
                        ascii_lower_in_place(&mut needle);
                    }
                    self.substr_candidates(&needle, q.match_case, q.whole_word)
                };
                acc = Some(match acc {
                    None => cands,
                    Some(prev) => Self::sorted_intersect(&prev, &cands),
                });
                if acc.as_ref().map_or(false, |v| v.is_empty()) {
                    break;
                }
            }
            matched = acc.unwrap_or_default();
        } else {
            matched = match self.posting_candidates(&exts, &drives) {
                Some(v) => v,
                None => (0..self.len() as u32).collect(),
            };
        }

        stage!("candidates={}", matched.len());
        // 通用过滤
        matched.retain(|&i| {
            if self.is_tomb(i) {
                return false;
            }
            if let Some(d) = &drives {
                if !d.contains(&self.drive[i as usize]) {
                    return false;
                }
            }
            if q.files_only && self.is_dir(i) {
                return false;
            }
            if let Some(ex) = &exts {
                if !self.matches_ext(i, ex) {
                    return false;
                }
            }
            true
        });

        // 排序：Python 的 list.sort(reverse=True) 对等值元素保持原顺序（稳定），
        // 因此这里用「反转比较器」而不是对结果 reverse()，否则等值组会被翻掉。
        let base = q.sort.rsplit_once('-').map(|(b, _)| b).unwrap_or(&q.sort);
        let desc = q.sort.ends_with("-desc");
        match base {
            "size" => {
                if desc {
                    matched.sort_by(|&a, &b| self.size[b as usize].cmp(&self.size[a as usize]));
                } else {
                    matched.sort_by(|&a, &b| self.size[a as usize].cmp(&self.size[b as usize]));
                }
            }
            "date-modified" | "date" => {
                if desc {
                    matched.sort_by(|&a, &b| self.mtime[b as usize].cmp(&self.mtime[a as usize]));
                } else {
                    matched.sort_by(|&a, &b| self.mtime[a as usize].cmp(&self.mtime[b as usize]));
                }
            }
            "path" => {
                let mut with_paths: Vec<(u32, Vec<u8>)> = matched
                    .iter()
                    .map(|&i| {
                        let mut chain = Vec::with_capacity(16);
                        let mut buf = Vec::with_capacity(256);
                        self.full_path_into(i, &mut chain, &mut buf);
                        ascii_lower_in_place(&mut buf);
                        (i, buf)
                    })
                    .collect();
                if desc {
                    with_paths.sort_by(|a, b| b.1.cmp(&a.1));
                } else {
                    with_paths.sort_by(|a, b| a.1.cmp(&b.1));
                }
                matched = with_paths.into_iter().map(|(i, _)| i).collect();
            }
            _ => {
                if desc {
                    matched.sort_by(|&a, &b| self.lower_bytes(b).cmp(self.lower_bytes(a)));
                } else {
                    matched.sort_by(|&a, &b| self.lower_bytes(a).cmp(self.lower_bytes(b)));
                }
            }
        }

        stage!("filtered={}", matched.len());
        let total = matched.len();
        let start = q.offset.min(total);
        let end = (start + q.limit).min(total);
        let page = &matched[start..end];

        let mut hits = Vec::with_capacity(page.len());
        for &i in page {
            let full = self.full_path(i);
            let name = self.name(i).to_string();
            let is_folder = self.is_dir(i);
            let ext = if !is_folder {
                name.rsplit_once('.').and_then(|(_, e)| {
                    if e.is_empty() || e.len() > 16 {
                        None
                    } else {
                        Some(e.to_ascii_lowercase())
                    }
                })
            } else {
                None
            };
            let mt = self.mtime[i as usize];
            hits.push(Hit {
                index: i,
                name: name.clone(),
                path: Self::parent_path(&full),
                full_path: full,
                is_folder,
                extension: ext,
                size: if is_folder {
                    None
                } else {
                    Some(self.size[i as usize])
                },
                date_modified: if mt == 0 { None } else { Some(mt) },
            });
        }

        Ok(SearchResult {
            total,
            hits,
            elapsed_ms: t0.elapsed().as_secs_f64() * 1000.0,
        })
    }

    #[inline]
    fn matches_ext(&self, i: u32, exts: &HashSet<String>) -> bool {
        if self.is_dir(i) {
            return false;
        }
        let name = self.lower_bytes(i);
        match name.iter().rposition(|&b| b == b'.') {
            Some(p) if p + 1 < name.len() => {
                let ext = std::str::from_utf8(&name[p + 1..]).unwrap_or("");
                exts.contains(ext)
            }
            _ => false,
        }
    }

    // -- 序列化支撑（给 persist 用，零拷贝暴露内部数组） ----------------------

    pub fn roots(&self) -> &[String] {
        &self.roots
    }

    #[allow(clippy::type_complexity)]
    pub fn parts(
        &self,
    ) -> (
        &[u8],
        &[u8],
        &[u32],
        &[u16],
        &[i32],
        &[u8],
        &[i64],
        &[i64],
        &[u8],
    ) {
        (
            &self.name_blob,
            &self.lower_blob,
            &self.off,
            &self.nlen,
            &self.parent,
            &self.flags,
            &self.size,
            &self.mtime,
            &self.drive,
        )
    }

    /// 由外部数组直接构造（反序列化 / Python 传入）。
    #[allow(clippy::too_many_arguments)]
    pub fn from_parts(
        name_blob: Vec<u8>,
        lower_blob: Vec<u8>,
        off: Vec<u32>,
        nlen: Vec<u16>,
        parent: Vec<i32>,
        flags: Vec<u8>,
        size: Vec<i64>,
        mtime: Vec<i64>,
        drive: Vec<u8>,
        roots: Vec<String>,
        mode: u8,
    ) -> Result<Index, String> {
        let n = off.len();
        if lower_blob.len() != name_blob.len()
            || nlen.len() != n
            || parent.len() != n
            || flags.len() != n
            || size.len() != n
            || mtime.len() != n
            || drive.len() != n
        {
            return Err("索引数组长度不一致".into());
        }
        if let (Some(&first), Some(&last)) = (off.first(), off.last()) {
            if first != 0 {
                return Err("off[0] 必须为 0".into());
            }
            let tail = *nlen.last().unwrap() as usize;
            if last as usize + tail > name_blob.len() {
                return Err("off/nlen 越界".into());
            }
        }
        Ok(Index {
            name_blob,
            lower_blob,
            off,
            nlen,
            parent,
            flags,
            size,
            mtime,
            drive,
            roots,
            mode,
            ext_post: OnceLock::new(),
            drive_post: OnceLock::new(),
        })
    }
}

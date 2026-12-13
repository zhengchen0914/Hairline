//! 主界面：搜索框 + 过滤面板 + 结果表 + 状态栏。
//!
//! C 阶段第一增量：与现有 Qt 版功能对齐的最小闭环
//! （搜索 / 盘符 chip / 类型 / 精确后缀 / 结果内搜索 / 四个开关 /
//!   表头排序 / 分页 / 选中 / 双击打开 / 右键菜单 / 状态栏）。
//!
//! 设计要点：
//! - **响应式列宽**：按可用宽度分配，修掉 spike 里 150% 缩放溢出的问题
//! - 索引在后台线程建，界面先显示"索引中"，不阻塞首帧
//! - 所有颜色/字号来自 `theme`，不硬编码

use std::collections::BTreeSet;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::mpsc::{channel, Receiver};
use std::sync::Arc;
use std::time::Instant;

use eframe::egui;
use egui::{Align2, Color32, RichText, Sense, Stroke};
use hairline_core as hl;
use tray_icon::menu::{Menu, MenuEvent, MenuItem};
use tray_icon::{Icon, TrayIcon, TrayIconBuilder, TrayIconEvent};

use crate::theme as t;

/// 托盘（懒创建：必须在事件循环所在线程 init）
struct TrayState {
    _icon: TrayIcon,
    show_item: MenuItem,
    quit_item: MenuItem,
    last_tooltip: String,
    last_update: Instant,
}

/// 文件大类 → 后缀集合（与 Python 版保持同一份清单）
const TYPES: &[(&str, &str)] = &[
    ("全部类型", ""),
    ("图片", "jpg;jpeg;png;gif;bmp;webp;svg;ico;tif;tiff;heic;avif;psd"),
    ("视频", "mp4;mkv;avi;mov;wmv;flv;webm;m4v;mpg;mpeg;3gp;ts;rmvb;rm;vob"),
    ("音频", "mp3;flac;wav;aac;m4a;ogg;wma;ape;opus;mid;midi;aiff"),
    ("文档", "pdf;doc;docx;xls;xlsx;ppt;pptx;wps;et;dps;odt;ods;odp;rtf"),
    ("文本", "txt;md;log;ini;cfg;conf;json;xml;yaml;yml;csv;html;htm"),
    ("代码", "py;js;ts;c;cpp;h;hpp;java;go;rs;cs;php;rb;sh;bat;cmd;ps1;sql;vue;jsx;tsx"),
    ("压缩包", "zip;rar;7z;tar;gz;bz2;xz;iso;cab"),
    ("程序", "exe;msi;apk;appx;msix"),
];

const PAGE: usize = 2000;
const COLUMNS: [&str; 4] = ["名称", "大小", "修改时间", "所在路径"];

enum Engine {
    Scanning {
        count: Arc<AtomicUsize>,
        rx: Receiver<Result<(hl::Index, bool), String>>,
        started: Instant,
    },
    Ready(Arc<hl::Index>),
    Failed(String),
}

pub struct App {
    engine: Engine,
    drives: Vec<char>,
    drive_on: Vec<bool>,

    query: String,
    refine: String,
    ext_text: String,
    type_idx: usize,
    match_case: bool,
    match_path: bool,
    whole_word: bool,
    regex: bool,

    sort_col: usize,
    sort_desc: bool,
    limit: usize,

    hits: Vec<hl::Hit>,
    total: usize,
    query_ms: f64,
    selected: BTreeSet<usize>,
    /// Shift 连选的锚点
    anchor: Option<usize>,
    /// Ctrl+F 后置位：下一帧把焦点交给搜索框
    focus_search: bool,
    /// 搜索框 widget id（用于判断焦点，避免 Enter 冲突）
    search_id: Option<egui::Id>,
    /// 键盘移动选中后需要滚动到该行
    scroll_to_row: Option<usize>,
    /// 用户拖拽后的列宽（None = 每次按可用宽度响应式计算）
    col_w: Option<[f32; 4]>,
    tray: Option<TrayState>,
    tray_tried: bool,
    /// 关闭窗口时隐藏到托盘（HAIRLINE_TRAY_ON_CLOSE=1）
    tray_on_close: bool,

    boot: Instant,
    first_frame_logged: bool,
    status_msg: String,
    status_until: Option<Instant>,
}

impl App {
    pub fn new(drives_arg: Option<String>, boot: Instant) -> Self {
        let drives: Vec<char> = match drives_arg {
            Some(s) => s
                .chars()
                .filter(|c| c.is_ascii_alphabetic())
                .map(|c| c.to_ascii_uppercase())
                .collect(),
            None => hl::ready_drives(),
        };
        if drives.is_empty() {
            // 极端情况：没有任何固定盘
            return Self::failed("没有可索引的固定盘".into(), boot);
        }

        let count = Arc::new(AtomicUsize::new(0));
        let (tx, rx) = channel();
        let roots: Vec<String> = drives.iter().map(|d| format!("{}:\\", d)).collect();
        let drives_for_scan = drives.clone();
        let roots_for_warm = roots.clone();
        let c2 = Arc::clone(&count);
        std::thread::spawn(move || {
            let no_persist = std::env::var("HAIRLINE_NO_PERSIST").as_deref() == Ok("1");
            // 暖启动：缓存 roots 与本次一致则直接加载（与 Qt 版共用同一缓存文件）
            if !no_persist {
                if let Some(p) = persist_path() {
                    if let Ok(idx) = hl::load(&p) {
                        let mut got: Vec<String> = idx.roots().to_vec();
                        let mut want = roots_for_warm.clone();
                        got.sort();
                        want.sort();
                        if got == want {
                            let _ = c2.store(idx.len(), Ordering::Relaxed);
                            let _ = tx.send(Ok((idx, true)));
                            return;
                        }
                    }
                }
            }
            // 与 Qt 版一致：管理员优先 MFT（更全更快），失败回退遍历
            let res = if hl::is_admin() {
                hl::scan_mft(&drives_for_scan, |_msg| {
                    let _ = &c2;
                })
                .or_else(|_| hl::scan_traversal(&roots, |_msg| { let _ = &c2; }))
            } else {
                hl::scan_traversal(&roots, |_msg| { let _ = &c2; })
            };
            match res {
                Ok(i) => {
                    // 扫描结束后再做一次精确计数
                    c2.store(i.len(), Ordering::Relaxed);
                    // 冷启动落盘，下次暖启动
                    if !no_persist {
                        if let Some(p) = persist_path() {
                            let _ = hl::save(&i, &p);
                        }
                    }
                    let _ = tx.send(Ok((i, false)));
                }
                Err(e) => {
                    let _ = tx.send(Err(e));
                }
            }
        });

        Self {
            engine: Engine::Scanning { count, rx, started: Instant::now() },
            drive_on: vec![true; drives.len()],
            drives,
            query: String::new(),
            refine: String::new(),
            ext_text: String::new(),
            type_idx: 0,
            match_case: false,
            match_path: false,
            whole_word: false,
            regex: false,
            sort_col: 0,
            sort_desc: false,
            limit: PAGE,
            hits: Vec::new(),
            total: 0,
            query_ms: 0.0,
            selected: BTreeSet::new(),
            anchor: None,
            focus_search: false,
            search_id: None,
            scroll_to_row: None,
            col_w: None,
            tray: None,
            tray_tried: false,
            tray_on_close: std::env::var("HAIRLINE_TRAY_ON_CLOSE").as_deref() == Ok("1"),
            boot,
            first_frame_logged: false,
            status_msg: String::new(),
            status_until: None,
        }
    }

    fn failed(msg: String, boot: Instant) -> Self {
        Self {
            engine: Engine::Failed(msg),
            drives: Vec::new(),
            drive_on: Vec::new(),
            query: String::new(),
            refine: String::new(),
            ext_text: String::new(),
            type_idx: 0,
            match_case: false,
            match_path: false,
            whole_word: false,
            regex: false,
            sort_col: 0,
            sort_desc: false,
            limit: PAGE,
            hits: Vec::new(),
            total: 0,
            query_ms: 0.0,
            selected: BTreeSet::new(),
            anchor: None,
            focus_search: false,
            search_id: None,
            scroll_to_row: None,
            col_w: None,
            tray: None,
            tray_tried: false,
            tray_on_close: false,
            boot,
            first_frame_logged: false,
            status_msg: String::new(),
            status_until: None,
        }
    }

    fn index(&self) -> Option<&Arc<hl::Index>> {
        match &self.engine {
            Engine::Ready(i) => Some(i),
            _ => None,
        }
    }

    fn sort_key(&self) -> String {
        let base = match self.sort_col {
            1 => "size",
            2 => "date-modified",
            3 => "path",
            _ => "name",
        };
        format!("{}-{}", base, if self.sort_desc { "desc" } else { "asc" })
    }

    /// 生效的后缀集合：精确后缀优先，其次大类；都没有则 None
    fn effective_exts(&self) -> Option<Vec<String>> {
        let manual: Vec<String> = self
            .ext_text
            .split(|c: char| c == ',' || c == ';' || c == '，' || c == '；' || c.is_whitespace())
            .map(|s| s.trim().trim_start_matches('.').to_lowercase())
            .filter(|s| !s.is_empty())
            .collect();
        if !manual.is_empty() {
            return Some(manual);
        }
        let (_, list) = TYPES[self.type_idx.min(TYPES.len() - 1)];
        if list.is_empty() {
            return None;
        }
        Some(list.split(';').map(|s| s.to_string()).collect())
    }

    fn selected_drives(&self) -> Option<Vec<String>> {
        let on: Vec<String> = self
            .drives
            .iter()
            .zip(self.drive_on.iter())
            .filter(|(_, &v)| v)
            .map(|(d, _)| d.to_string())
            .collect();
        if on.is_empty() {
            return Some(Vec::new()); // 明确表示"无选择"
        }
        if on.len() == self.drives.len() {
            return None; // 全选 = 不限制
        }
        Some(on)
    }

    fn build_query(&self) -> hl::Query {
        hl::Query {
            text: self.query.clone(),
            refine: self.refine.clone(),
            drives: self.selected_drives(),
            exts: self.effective_exts(),
            files_only: self.effective_exts().is_some(),
            match_case: self.match_case,
            match_path: self.match_path,
            whole_word: self.whole_word,
            regex: self.regex,
            sort: self.sort_key(),
            offset: 0,
            limit: self.limit,
        }
    }

    fn run_query(&mut self) {
        let Some(idx) = self.index().cloned() else {
            return;
        };
        // 一个盘都没选：清空而不是返回全盘结果
        if let Some(v) = &self.selected_drives() {
            if v.is_empty() {
                self.hits.clear();
                self.total = 0;
                self.selected.clear();
                self.query_ms = 0.0;
                return;
            }
        }
        // 与 Qt 版一致：完全没有搜索条件时清空，而不是列出全盘
        let exts = self.effective_exts();
        let drives_limited = self
            .selected_drives()
            .map(|v| v.len() < self.drives.len())
            .unwrap_or(false);
        if self.query.trim().is_empty()
            && self.refine.trim().is_empty()
            && exts.is_none()
            && !drives_limited
        {
            self.hits.clear();
            self.total = 0;
            self.selected.clear();
            self.query_ms = 0.0;
            return;
        }
        let q = self.build_query();
        let t0 = Instant::now();
        match idx.search(&q) {
            Ok(r) => {
                self.total = r.total;
                self.hits = r.hits;
                self.query_ms = t0.elapsed().as_secs_f64() * 1000.0;
                self.selected.clear();
                self.anchor = None;
            }
            Err(e) => self.flash(format!("查询失败：{e}")),
        }
    }

    fn flash(&mut self, msg: String) {
        self.status_msg = msg;
        self.status_until = Some(Instant::now() + std::time::Duration::from_secs(6));
    }

    /// 导出已加载结果为 CSV（UTF-8 BOM，Excel 可直接打开）。
    fn export_csv(&mut self) {
        if self.hits.is_empty() {
            self.flash("没有可导出的结果".into());
            return;
        }
        let stamp = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|d| d.as_secs())
            .unwrap_or(0);
        let default_name = format!("hairline_{}.csv", stamp);
        let picked = rfd::FileDialog::new()
            .set_file_name(&default_name)
            .add_filter("CSV 文件", &["csv"])
            .save_file();
        let Some(path) = picked else {
            return; // 用户取消
        };
        let out = build_csv(&self.hits);
        match std::fs::write(&path, out.as_bytes()) {
            Ok(_) => self.flash(format!(
                "已导出 {} 条 → {}",
                self.hits.len(),
                path.display()
            )),
            Err(e) => self.flash(format!("导出失败：{e}")),
        }
    }

    fn poll_scan(&mut self, ctx: &egui::Context) {
        if let Engine::Scanning { rx, started, count } = &self.engine {
            match rx.try_recv() {
                Ok(Ok((idx, warm))) => {
                    let n = idx.len();
                    let secs = started.elapsed().as_secs_f64();
                    eprintln!(
                        "SCAN_DONE mode={} entries={} secs={:.2} warm={} indexMB={}",
                        if idx.mode == 1 { "mft" } else { "traversal" },
                        n, secs, warm, idx.stats().total_bytes / 1048576
                    );
                    self.engine = Engine::Ready(Arc::new(idx));
                    self.flash(if warm {
                        format!("暖启动 · {n} 条 · {secs:.2} 秒")
                    } else {
                        format!("索引就绪：{n} 条，{secs:.1} 秒")
                    });
                    self.run_query();
                    ctx.request_repaint();
                }
                Ok(Err(e)) => {
                    self.engine = Engine::Failed(e.clone());
                    self.flash(format!("索引失败：{e}"));
                }
                Err(std::sync::mpsc::TryRecvError::Empty) => {
                    let _ = count;
                    ctx.request_repaint_after(std::time::Duration::from_millis(200));
                }
                Err(std::sync::mpsc::TryRecvError::Disconnected) => {
                    self.engine = Engine::Failed("索引线程异常退出".into());
                }
            }
        }
    }
}

impl eframe::App for App {
    fn update(&mut self, ctx: &egui::Context, _frame: &mut eframe::Frame) {
        if !self.first_frame_logged {
            self.first_frame_logged = true;
            eprintln!("STARTUP first_frame={}ms", self.boot.elapsed().as_millis());
        }
        self.poll_scan(ctx);
        self.pump_tray(ctx);

        // 关闭窗口：托盘模式下改为隐藏，退出走托盘菜单
        if ctx.input(|i| i.viewport().close_requested()) && self.tray_on_close && self.tray.is_some()
        {
            ctx.send_viewport_cmd(egui::ViewportCommand::CancelClose);
            ctx.send_viewport_cmd(egui::ViewportCommand::Visible(false));
        }

        // 快捷键：Ctrl+F 聚焦搜索、F5 刷新、Esc 清除选中、↑↓ 移动选中、Enter 打开
        let (ctrl_f, ctrl_e, f5, esc, enter, up, down, search_focused) = ctx.input(|i| {
            (
                i.modifiers.command && i.key_pressed(egui::Key::F),
                i.modifiers.command && i.key_pressed(egui::Key::E),
                i.key_pressed(egui::Key::F5),
                i.key_pressed(egui::Key::Escape),
                i.key_pressed(egui::Key::Enter),
                i.key_pressed(egui::Key::ArrowUp),
                i.key_pressed(egui::Key::ArrowDown),
                i.focused,
            )
        });
        if ctrl_e {
            self.export_csv();
        }
        // 焦点是否在搜索框上（搜索框有自己的文本 id，这里用 memory 查询更稳）
        let in_search = self
            .search_id
            .map(|id| ctx.memory(|m| m.has_focus(id)))
            .unwrap_or(search_focused);
        if ctrl_f {
            self.focus_search = true;
        }
        if f5 {
            self.run_query();
        }
        if esc {
            self.selected.clear();
            self.anchor = None;
        }
        if !self.hits.is_empty() && !in_search {
            let cur = self.selected.iter().next_back().copied();
            if down || up {
                let next = match (cur, down) {
                    (None, _) => 0,
                    (Some(c), true) => (c + 1).min(self.hits.len() - 1),
                    (Some(c), false) => c.saturating_sub(1),
                };
                self.selected.clear();
                self.selected.insert(next);
                self.anchor = Some(next);
                self.scroll_to_row = Some(next);
            }
            if enter && self.hits.len() > 0 {
                if let Some(&i) = self.selected.iter().next() {
                    if let Some(h) = self.hits.get(i) {
                        open_path(&h.full_path);
                    }
                }
            }
        }

        egui::TopBottomPanel::top("search_panel")
            .frame(egui::Frame::default().fill(t::BG).inner_margin(egui::Margin::symmetric(16.0, 12.0)))
            .show(ctx, |ui| self.ui_search(ui));

        egui::TopBottomPanel::bottom("status")
            .frame(egui::Frame::default().fill(t::BG).inner_margin(egui::Margin::symmetric(16.0, 8.0)))
            .show(ctx, |ui| self.ui_status(ui));

        egui::CentralPanel::default()
            .frame(egui::Frame::default().fill(t::BG).inner_margin(egui::Margin::symmetric(16.0, 0.0)))
            .show(ctx, |ui| self.ui_table(ui));
    }
}

impl App {
    // ---------- 顶部：搜索框 + 过滤面板 ----------

    /// 托盘：懒初始化 + 事件轮询 + 提示更新。
    fn pump_tray(&mut self, ctx: &egui::Context) {
        if self.tray.is_none() && !self.tray_tried {
            self.tray_tried = true;
            self.tray = build_tray();
            if self.tray.is_none() {
                eprintln!("TRAY 初始化失败（不影响主窗口）");
            } else {
                eprintln!("TRAY ok");
            }
        }
        let Some(tray) = self.tray.as_mut() else {
            return;
        };

        // 菜单事件
        while let Ok(ev) = MenuEvent::receiver().try_recv() {
            if ev.id == tray.show_item.id() {
                ctx.send_viewport_cmd(egui::ViewportCommand::Visible(true));
                ctx.send_viewport_cmd(egui::ViewportCommand::Focus);
            } else if ev.id == tray.quit_item.id() {
                ctx.send_viewport_cmd(egui::ViewportCommand::Close);
            }
        }
        // 双击托盘图标 → 显示窗口
        while let Ok(ev) = TrayIconEvent::receiver().try_recv() {
            if matches!(ev, TrayIconEvent::DoubleClick { .. }) {
                ctx.send_viewport_cmd(egui::ViewportCommand::Visible(true));
                ctx.send_viewport_cmd(egui::ViewportCommand::Focus);
            }
        }

        // 提示文本（2 秒节流）
        if tray.last_update.elapsed() >= std::time::Duration::from_secs(2) {
            tray.last_update = Instant::now();
            let tip = format!(
                "Hairline · {} · 命中 {}",
                match &self.engine {
                    Engine::Scanning { .. } => "索引中".to_string(),
                    Engine::Failed(_) => "索引失败".to_string(),
                    Engine::Ready(i) => format!("{} 条", i.len()),
                },
                self.total
            );
            if tip != tray.last_tooltip {
                let _ = tray._icon.set_tooltip(Some(&tip));
                tray.last_tooltip = tip;
            }
        }
    }

    fn ui_search(&mut self, ui: &mut egui::Ui) {
        let mut changed = false;

        // 搜索框（全屏唯一焦点）
        let resp = ui.add(
            egui::TextEdit::singleline(&mut self.query)
                .hint_text("搜索文件名…  多个词空格分隔＝同时包含")
                .font(t::font_search())
                .desired_width(f32::INFINITY)
                .margin(egui::vec2(12.0, 9.0))
                .vertical_align(egui::Align::Center),
        );
        self.search_id = Some(resp.id);
        if self.focus_search {
            resp.request_focus();
            self.focus_search = false;
        }
        if resp.changed() {
            changed = true;
        }

        ui.add_space(t::GAP_S);

        // 过滤面板：一个白底表面，标签列右对齐
        egui::Frame::none()
            .fill(t::SURFACE)
            .stroke(t::border())
            .rounding(t::radius_l())
            .inner_margin(egui::Margin::symmetric(12.0, 10.0))
            .show(ui, |ui| {
                // 结果内搜索
                ui.horizontal(|ui| {
                    label(ui, "在结果中搜索", 84.0);
                    if ui
                        .add(
                            egui::TextEdit::singleline(&mut self.refine)
                                .hint_text("可选：在当前结果里再过滤")
                                .desired_width(f32::INFINITY)
                                .margin(egui::vec2(10.0, 6.0)),
                        )
                        .changed()
                    {
                        changed = true;
                    }
                });
                ui.add_space(t::GAP_XS);

                // 盘符 chips
                ui.horizontal(|ui| {
                    label(ui, "盘符", 84.0);
                    let mut all_on = self.drive_on.iter().all(|&v| v);
                    if clickable_chip(ui, "全选", all_on) {
                        all_on = true;
                        for v in self.drive_on.iter_mut() {
                            *v = true;
                        }
                        changed = true;
                    }
                    for (i, d) in self.drives.clone().iter().enumerate() {
                        let on = self.drive_on[i];
                        if clickable_chip(ui, &format!("{}:", d), on) {
                            self.drive_on[i] = !on;
                            changed = true;
                        }
                    }
                });
                ui.add_space(t::GAP_XS);

                // 类型 + 精确后缀
                ui.horizontal(|ui| {
                    label(ui, "类型", 84.0);
                    let exts_active = !self.ext_text.trim().is_empty();
                    ui.add_enabled_ui(!exts_active && !self.regex, |ui| {
                        egui::ComboBox::from_id_source("type_combo")
                            .selected_text(TYPES[self.type_idx].0)
                            .width(104.0)
                            .show_ui(ui, |ui| {
                                for (i, (name, _)) in TYPES.iter().enumerate() {
                                    if ui
                                        .selectable_value(&mut self.type_idx, i, *name)
                                        .clicked()
                                    {
                                        changed = true;
                                    }
                                }
                            });
                    });
                    if ui
                        .add(
                            egui::TextEdit::singleline(&mut self.ext_text)
                                .hint_text("精确后缀（可选，优先于左侧大类）：pdf,docx 或 .mp4;.mkv")
                                .desired_width(f32::INFINITY)
                                .margin(egui::vec2(10.0, 6.0)),
                        )
                        .changed()
                    {
                        changed = true;
                    }
                });
                ui.add_space(t::GAP_XS);

                // 四个开关 + 未加载提示
                ui.horizontal(|ui| {
                    label(ui, "", 84.0);
                    for (flag, text) in [
                        (&mut self.match_case, "区分大小写"),
                        (&mut self.match_path, "匹配路径"),
                        (&mut self.whole_word, "全词匹配"),
                        (&mut self.regex, "正则表达式"),
                    ] {
                        if ui.add(egui::Checkbox::new(flag, RichText::new(text).size(12.0))).changed() {
                            changed = true;
                        }
                    }
                    ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                        if self.hits.len() < self.total {
                            ui.label(
                                RichText::new(format!(
                                    "还有 {} 条未加载",
                                    self.total - self.hits.len()
                                ))
                                .size(12.0)
                                .color(t::TEXT_SECOND),
                            );
                        }
                    });
                });
            });

        if changed {
            self.run_query();
        }
    }

    // ---------- 底部状态栏 ----------
    fn ui_status(&mut self, ui: &mut egui::Ui) {
        ui.horizontal(|ui| {
            let engine_info = match &self.engine {
                Engine::Scanning { started, .. } => format!(
                    "正在建立索引… 已用 {:.1} 秒（全盘约 8 秒）",
                    started.elapsed().as_secs_f64()
                ),
                Engine::Failed(e) => format!("索引失败：{e}"),
                Engine::Ready(i) => {
                    let mode = if i.mode == 1 { "MFT" } else { "遍历" };
                    format!("Hairline 内核（{mode}）· {} 条", i.len())
                }
            };
            let stats = format!(
                "命中 {} · 已加载 {} · 查询 {:.1} ms",
                self.total,
                self.hits.len(),
                self.query_ms
            );
            ui.label(RichText::new(stats).size(12.0).color(t::TEXT_SECOND));
            ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                let enable = self.hits.len() < self.total;
                if ui
                    .add_enabled(enable, egui::Button::new(RichText::new("加载更多").size(12.0)))
                    .clicked()
                {
                    self.limit += PAGE;
                    self.run_query();
                }
                if ui
                    .add_enabled(
                        !self.hits.is_empty(),
                        egui::Button::new(RichText::new("导出 CSV…").size(12.0)),
                    )
                    .clicked()
                {
                    self.export_csv();
                }
                if let Some(until) = self.status_until {
                    if Instant::now() < until && !self.status_msg.is_empty() {
                        ui.label(
                            RichText::new(&self.status_msg)
                                .size(12.0)
                                .color(t::TEXT_SECOND),
                        );
                    }
                }
                ui.label(RichText::new(engine_info).size(12.0).color(t::TEXT_WEAK));
            });
        });
    }

    // ---------- 中间：结果表 ----------
    fn ui_table(&mut self, ui: &mut egui::Ui) {
        let avail = ui.available_width();
        let mut export_req = false;

        // 响应式列宽：固定列给像素，名称/路径按剩余比例分（150% 缩放不再溢出）
        let size_w = 88.0;
        let time_w = 132.0;
        let rest = (avail - size_w - time_w - 16.0).max(240.0);
        let name_w = (rest * 0.46).max(200.0);
        let path_w = (rest - name_w).max(120.0);
        let mut widths = [name_w, size_w, time_w, path_w];
        // 用户拖过列宽就以用户为准（但仍夹紧在可用范围内）
        if let Some(cw) = self.col_w {
            let scale = (avail - 16.0).max(240.0) / cw.iter().sum::<f32>().max(1.0);
            if (cw.iter().sum::<f32>() - (avail - 16.0)).abs() < 400.0 {
                widths = cw;
            } else {
                widths = cw.map(|w| w * scale);
            }
        }

        // 表头：手绘而非 Button —— egui 的 Button 文本是居中的，
        // 会和左对齐的单元格错位（Qt 版当年踩过同一个坑）。
        let sort_col = self.sort_col;
        let sort_desc = self.sort_desc;
        let mut header_click: Option<usize> = None;
        let mut dragged_cols: Option<[f32; 4]> = None;
        egui::Frame::none()
            .fill(t::SURFACE)
            .rounding(egui::Rounding {
                nw: 8.0,
                ne: 8.0,
                sw: 0.0,
                se: 0.0,
            })
            .show(ui, |ui| {
                let (rect, _) = ui
                    .allocate_exact_size(egui::vec2(ui.available_width(), t::HEADER_H), Sense::hover());
                let y = rect.center().y;
                let mut x = rect.left() + 8.0;
                for (i, name) in COLUMNS.iter().enumerate() {
                    let cell = egui::Rect::from_min_size(
                        egui::pos2(x - 8.0, rect.top()),
                        egui::vec2(widths[i], rect.height()),
                    );
                    let resp = ui.interact(cell, egui::Id::new(("hdr", i)), Sense::click());
                    if resp.clicked() {
                        header_click = Some(i);
                    }
                    if resp.hovered() {
                        ui.painter().rect_filled(cell, 0.0, t::ROW_HOVER);
                    }
                    let arrow = if i == sort_col {
                        if sort_desc {
                            " ▼"
                        } else {
                            " ▲"
                        }
                    } else {
                        ""
                    };
                    let text = format!("{}{}", name, arrow);
                    let f = t::font_meta();
                    let g = ui
                        .painter()
                        .layout_no_wrap(text, f, t::TEXT_SECOND);
                    let px = if i == 1 {
                        // 大小列右对齐，与单元格一致
                        x + widths[i] - 8.0 - g.size().x
                    } else {
                        x
                    };
                    ui.painter()
                        .galley(egui::pos2(px, y - g.size().y / 2.0), g, t::TEXT_SECOND);
                    x += widths[i];
                }

                // 列宽拖拽把手（边界上 6px 宽的热区）
                for i in 0..3 {
                    let bx = rect.left() + 8.0 + widths[..=i].iter().sum::<f32>();
                    let handle = egui::Rect::from_min_size(
                        egui::pos2(bx - 3.0, rect.top()),
                        egui::vec2(6.0, rect.height()),
                    );
                    let h = ui.interact(handle, egui::Id::new(("coldrag", i)), Sense::drag());
                    if h.hovered() || h.dragged() {
                        ui.ctx().set_cursor_icon(egui::CursorIcon::ResizeHorizontal);
                    }
                    if h.dragged() {
                        let d = h.drag_delta().x;
                        if d.abs() > 0.01 {
                            let mut w = widths;
                            w[i] = (w[i] + d).max(60.0);
                            w[i + 1] = (w[i + 1] - d).max(60.0);
                            dragged_cols = Some(w);
                        }
                    }
                }
            });
        if let Some(c) = dragged_cols {
            self.col_w = Some(c);
        }
        if let Some(i) = header_click {
            if sort_col == i {
                self.sort_desc = !sort_desc;
            } else {
                self.sort_col = i;
                self.sort_desc = false;
            }
            self.run_query();
        }
        ui.painter().hline(
            ui.min_rect().x_range(),
            ui.cursor().top(),
            Stroke::new(1.0, t::BORDER),
        );

        // 结果表（虚拟化）
        egui::Frame::none()
            .fill(t::SURFACE)
            .rounding(egui::Rounding {
                nw: 0.0,
                ne: 0.0,
                sw: 8.0,
                se: 8.0,
            })
            .show(ui, |ui| {
                let n = self.hits.len();
                let scroll_target = self.scroll_to_row.take();
                if let Some(r) = scroll_target {
                    ui.scroll_to_rect(
                        egui::Rect::from_min_size(
                            egui::pos2(ui.min_rect().left(), ui.min_rect().top() + r as f32 * t::ROW_H),
                            egui::vec2(ui.available_width(), t::ROW_H),
                        ),
                        Some(egui::Align::Center),
                    );
                }
                egui::ScrollArea::vertical()
                    .auto_shrink([false, false])
                    .show_rows(ui, t::ROW_H, n, |ui, range| {
                        for row in range {
                            let hit = &self.hits[row];
                            let (rect, resp) = ui.allocate_exact_size(
                                egui::vec2(ui.available_width(), t::ROW_H),
                                Sense::click(),
                            );
                            let selected = self.selected.contains(&row);
                            if selected {
                                ui.painter().rect_filled(rect, 0.0, t::ACCENT_SOFT);
                            } else if resp.hovered() {
                                ui.painter().rect_filled(rect, 0.0, t::ROW_HOVER);
                            }
                            if !selected {
                                ui.painter().hline(
                                    rect.x_range(),
                                    rect.bottom(),
                                    Stroke::new(1.0, t::ROW_LINE),
                                );
                            }

                            let y = rect.center().y;
                            let mut x = rect.left() + 8.0;
                            let f = t::font_body_row();

                            let (icon, name) = if hit.is_folder {
                                ("▸ ", hit.name.as_str())
                            } else {
                                ("  ", hit.name.as_str())
                            };
                            paint(
                                ui,
                                x,
                                y,
                                widths[0] - 8.0,
                                &format!("{}{}", icon, name),
                                f.clone(),
                                if hit.is_folder { t::TEXT_SECOND } else { t::TEXT },
                            );
                            x += widths[0];

                            let size_txt = if hit.is_folder {
                                "-".to_string()
                            } else {
                                hit.size.map(human).unwrap_or_else(|| "-".into())
                            };
                            paint_right(ui, x + widths[1] - 8.0, y, &size_txt, f.clone(), t::TEXT_SECOND);
                            x += widths[1];

                            let time_txt = hit
                                .date_modified
                                .map(fmt_time)
                                .unwrap_or_else(|| "-".to_string());
                            paint(ui, x, y, widths[2], &time_txt, f.clone(), t::TEXT_SECOND);
                            x += widths[2];

                            paint(ui, x, y, widths[3] - 8.0, &hit.path, f, t::TEXT_WEAK);

                            if resp.clicked() {
                                let mods = ui.input(|i| i.modifiers);
                                if mods.shift && self.anchor.is_some() {
                                    let a = self.anchor.unwrap_or(row);
                                    let (lo, hi) = if a <= row { (a, row) } else { (row, a) };
                                    self.selected.clear();
                                    for i in lo..=hi {
                                        self.selected.insert(i);
                                    }
                                } else if mods.command || mods.ctrl {
                                    if !self.selected.insert(row) {
                                        self.selected.remove(&row);
                                    }
                                    self.anchor = Some(row);
                                } else {
                                    self.selected.clear();
                                    self.selected.insert(row);
                                    self.anchor = Some(row);
                                }
                            }
                            if resp.double_clicked() {
                                open_path(&hit.full_path);
                            }
                            let full = hit.full_path.clone();
                            // 右键菜单作用于整个选中集（右键未选中行时先把它设为选中）
                            let mut targets: Vec<String> = if self.selected.contains(&row)
                                && !self.selected.is_empty()
                            {
                                self.selected
                                    .iter()
                                    .filter_map(|&i| self.hits.get(i).map(|h| h.full_path.clone()))
                                    .collect()
                            } else {
                                vec![full.clone()]
                            };
                            if targets.is_empty() {
                                targets.push(full.clone());
                            }
                            let n_sel = targets.len();
                            resp.context_menu(|ui| {
                                let suffix = if n_sel > 1 {
                                    format!("（{n_sel} 项）")
                                } else {
                                    String::new()
                                };
                                if ui.button(format!("打开{suffix}")).clicked() {
                                    for p in targets.iter().take(10) {
                                        open_path(p);
                                    }
                                    ui.close_menu();
                                }
                                if ui.button("打开所在文件夹并选中").clicked() {
                                    select_in_explorer(&full);
                                    ui.close_menu();
                                }
                                if ui.button(format!("复制完整路径{suffix}")).clicked() {
                                    ui.output_mut(|o| o.copied_text = targets.join("\n"));
                                    ui.close_menu();
                                }
                                if ui.button("导出为 CSV…").clicked() {
                                    export_req = true;
                                    ui.close_menu();
                                }
                            });
                        }
                        if n == 0 {
                            ui.add_space(24.0);
                            ui.vertical_centered(|ui| {
                                ui.label(
                                    RichText::new(match &self.engine {
                                        Engine::Scanning { .. } => "正在建立索引…",
                                        _ if self.query.is_empty()
                                            && self.refine.is_empty()
                                            && self.ext_text.is_empty() =>
                                        {
                                            "输入关键词开始搜索"
                                        }
                                        _ => "无结果",
                                    })
                                    .size(12.0)
                                    .color(t::TEXT_WEAK),
                                );
                            });
                        }
                    });
            });

        if export_req {
            self.export_csv();
        }
    }
}

// ---------- 小工具 ----------

fn label(ui: &mut egui::Ui, text: &str, width: f32) {
    if width > 0.0 {
        ui.allocate_ui_with_layout(
            egui::vec2(width, 24.0),
            egui::Layout::right_to_left(egui::Align::Center),
            |ui| {
                ui.label(RichText::new(text).size(12.0).color(t::TEXT_SECOND));
            },
        );
    } else {
        ui.add_space(width);
    }
}

fn clickable_chip(ui: &mut egui::Ui, text: &str, on: bool) -> bool {
    let (fill, stroke, fg) = if on {
        (t::ACCENT_SOFT, Stroke::new(1.0, Color32::from_rgb(0xB9, 0xCB, 0xF5)), Color32::from_rgb(0x24, 0x42, 0x9E))
    } else {
        (Color32::from_rgb(0xF1, 0xF3, 0xF6), t::border(), t::TEXT_SECOND)
    };
    let btn = egui::Button::new(RichText::new(format!("{} {}", if on { "☑" } else { "☐" }, text)).size(12.0).color(fg))
        .fill(fill)
        .stroke(stroke)
        .rounding(t::radius_s());
    ui.add(btn).clicked()
}

fn paint(ui: &egui::Ui, x: f32, y: f32, max_w: f32, text: &str, font: egui::FontId, color: Color32) {
    let galley = ui.painter().layout(
        clip_to(text, &font, ui, max_w),
        font,
        color,
        max_w,
    );
    ui.painter()
        .galley(egui::pos2(x, y - galley.size().y / 2.0), galley, color);
}

fn paint_right(ui: &egui::Ui, right_x: f32, y: f32, text: &str, font: egui::FontId, color: Color32) {
    let galley = ui.painter().layout_no_wrap(text.to_string(), font, color);
    let w = galley.size().x;
    ui.painter()
        .galley(egui::pos2(right_x - w, y - galley.size().y / 2.0), galley, color);
}

/// 按像素宽度做省略（用 egui 的 galley 度量，比按字符截断准）
fn clip_to(text: &str, font: &egui::FontId, ui: &egui::Ui, max_w: f32) -> String {
    let full = ui.painter().layout_no_wrap(text.to_string(), font.clone(), Color32::BLACK);
    if full.size().x <= max_w {
        return text.to_string();
    }
    let chars: Vec<char> = text.chars().collect();
    let mut lo = 0usize;
    let mut hi = chars.len();
    while lo < hi {
        let mid = (lo + hi) / 2;
        let s: String = chars[..mid].iter().collect::<String>() + "…";
        let w = ui
            .painter()
            .layout_no_wrap(s, font.clone(), Color32::BLACK)
            .size()
            .x;
        if w <= max_w {
            lo = mid + 1;
        } else {
            hi = mid;
        }
    }
    let take = lo.saturating_sub(1).max(1);
    chars[..take.min(chars.len())].iter().collect::<String>() + "…"
}

fn open_path(p: &str) {
    let _ = std::process::Command::new("cmd")
        .args(["/C", "start", "", p])
        .spawn();
}

fn select_in_explorer(p: &str) {
    let _ = std::process::Command::new("explorer.exe")
        .arg(format!("/select,{}", p))
        .spawn();
}

fn human(n: i64) -> String {
    let mut v = n as f64;
    for unit in ["B", "KB", "MB", "GB", "TB"] {
        if v < 1024.0 || unit == "TB" {
            return if unit == "B" {
                format!("{} B", n)
            } else {
                format!("{:.1} {}", v, unit)
            };
        }
        v /= 1024.0;
    }
    format!("{} B", n)
}

fn fmt_time(ts: i64) -> String {
    // 转本地时间需要时区库；这里用 UTC+8（目标用户在国内）近似，
    // 后续可用 chrono::Local 替换。
    let secs = (ts + 8 * 3600).max(0) as u64;
    let days = secs / 86400;
    let rem = secs % 86400;
    let (y, m, d) = civil_from_days(days as i64);
    format!(
        "{:04}-{:02}-{:02} {:02}:{:02}",
        y,
        m,
        d,
        rem / 3600,
        (rem % 3600) / 60
    )
}

/// CSV 用的完整时间（含秒）
fn fmt_time_secs(ts: i64) -> String {
    let secs = (ts + 8 * 3600).max(0) as u64;
    let days = secs / 86400;
    let rem = secs % 86400;
    let (y, m, d) = civil_from_days(days as i64);
    format!(
        "{:04}-{:02}-{:02} {:02}:{:02}:{:02}",
        y,
        m,
        d,
        rem / 3600,
        (rem % 3600) / 60,
        rem % 60
    )
}

/// CSV 字段转义：含逗号/引号/换行时用双引号包裹，内部引号翻倍
fn csv_field(s: &str) -> String {
    if s.contains(',') || s.contains('"') || s.contains('\n') || s.contains('\r') {
        format!("\"{}\"", s.replace('"', "\"\""))
    } else {
        s.to_string()
    }
}

/// 生成 CSV 文本（含 BOM，Excel 直接打开不乱码）。
fn build_csv(hits: &[hl::Hit]) -> String {
    let mut out = String::from("\u{feff}名称,完整路径,所在路径,类型,大小(字节),修改时间\r\n");
    for h in hits {
        let kind = if h.is_folder { "文件夹" } else { "文件" };
        let size = h.size.map(|s| s.to_string()).unwrap_or_default();
        let mtime = h.date_modified.map(fmt_time_secs).unwrap_or_default();
        out.push_str(&format!(
            "{},{},{},{},{},{}\r\n",
            csv_field(&h.name),
            csv_field(&h.full_path),
            csv_field(&h.path),
            csv_field(kind),
            size,
            csv_field(&mtime)
        ));
    }
    out
}

/// 构建托盘图标 + 菜单（必须在事件循环线程调用）。
fn build_tray() -> Option<TrayState> {
    let png = include_bytes!("../../../design/hairline_icon.png");
    let img = image::load_from_memory(png).ok()?.to_rgba8();
    let small = image::imageops::resize(&img, 32, 32, image::imageops::FilterType::Lanczos3);
    let icon = Icon::from_rgba(small.into_raw(), 32, 32).ok()?;

    let menu = Menu::new();
    let show_item = MenuItem::new("显示窗口", true, None);
    let quit_item = MenuItem::new("退出 Hairline", true, None);
    menu.append(&show_item).ok()?;
    menu.append(&tray_icon::menu::PredefinedMenuItem::separator()).ok()?;
    menu.append(&quit_item).ok()?;

    let icon = TrayIconBuilder::new()
        .with_menu(Box::new(menu))
        .with_tooltip("Hairline")
        .with_icon(icon)
        .build()
        .ok()?;

    Some(TrayState {
        _icon: icon,
        show_item,
        quit_item,
        last_tooltip: String::new(),
        last_update: Instant::now() - std::time::Duration::from_secs(5),
    })
}

/// 索引缓存路径：与 Qt 版共用 `%LOCALAPPDATA%\Hairline\index_rust.hlid`，
/// 同一 core 持久化格式，两版可互相暖启动。
fn persist_path() -> Option<std::path::PathBuf> {
    let base = std::env::var("LOCALAPPDATA").ok()?;
    let dir = std::path::PathBuf::from(base).join("Hairline");
    std::fs::create_dir_all(&dir).ok()?;
    Some(dir.join("index_rust.hlid"))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn hit(name: &str, full: &str, path: &str, is_dir: bool, size: Option<i64>) -> hl::Hit {
        hl::Hit {
            index: 0,
            name: name.into(),
            path: path.into(),
            full_path: full.into(),
            is_folder: is_dir,
            extension: None,
            size,
            date_modified: None,
        }
    }

    #[test]
    fn csv_escapes_special_chars() {
        assert_eq!(csv_field("plain"), "plain");
        assert_eq!(csv_field("a,b"), "\"a,b\"");
        assert_eq!(csv_field("say \"hi\""), "\"say \"\"hi\"\"\"");
        assert_eq!(csv_field("line\nbreak"), "\"line\nbreak\"");
    }

    #[test]
    fn csv_has_bom_header_and_rows() {
        let rows = vec![
            hit("报告,终版.docx", r"E:\a\报告,终版.docx", r"E:\a", false, Some(1234)),
            hit("目录", r"E:\b\目录", r"E:\b", true, None),
        ];
        let csv = build_csv(&rows);
        assert!(csv.starts_with('\u{feff}'), "需要 BOM");
        assert!(csv.contains("名称,完整路径,所在路径,类型,大小(字节),修改时间"));
        assert!(csv.contains("\"报告,终版.docx\""), "含逗号要加引号");
        assert!(csv.contains(",1234,"), "大小原样输出");
        assert!(csv.contains("文件夹"));
        assert_eq!(csv.lines().count(), 3, "表头 + 2 行");
    }

    #[test]
    fn human_size_units() {
        assert_eq!(human(999), "999 B");
        assert_eq!(human(1024), "1.0 KB");
        assert_eq!(human(1536), "1.5 KB");
        assert_eq!(human(1024 * 1024), "1.0 MB");
    }

    #[test]
    fn time_format_is_local_plus8() {
        // 2024-01-01 00:00:00 UTC = 2024-01-01 08:00 本地(+8)
        assert_eq!(fmt_time(1_704_067_200), "2024-01-01 08:00");
        assert_eq!(fmt_time_secs(1_704_067_200), "2024-01-01 08:00:00");
    }
}

fn civil_from_days(z: i64) -> (i64, u32, u32) {
    let z = z + 719468;
    let era = if z >= 0 { z } else { z - 146096 } / 146097;
    let doe = (z - era * 146097) as u64;
    let yoe = (doe - doe / 1460 + doe / 36524 - doe / 146096) / 365;
    let y = yoe as i64 + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = (doy - (153 * mp + 2) / 5 + 1) as u32;
    let m = if mp < 10 { mp + 3 } else { mp - 9 } as u32;
    (if m <= 2 { y + 1 } else { y }, m, d)
}

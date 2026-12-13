//! C 阶段技术验证（spike，不是产品代码）。
//!
//! 要验证的问题：
//! 1. 中文能否正常渲染（egui 默认无 CJK 字形，必须自己加载系统字体）
//! 2. 搜索框能否接受中文 IME 输入（egui 的 IME 支持是否够用）
//! 3. 1000+ 行结果表是否流畅（虚拟化滚动 + 点击表头排序）
//! 4. 启动时间、内存占用、二进制体积
//!
//! 运行后会打印 `STARTUP ...` / `MEM` 等指标到 stderr，供脚本采集。

use std::sync::Arc;
use std::time::Instant;

use eframe::egui;
use hairline_core as hl;

const PAGE: usize = 2000;

fn main() -> eframe::Result<()> {
    let t_main = Instant::now();

    // ---- 建索引（真实数据：E 盘或命令行指定）----
    let drives: Vec<char> = std::env::args()
        .nth(1)
        .map(|s| s.chars().filter(|c| c.is_ascii_alphabetic()).collect())
        .unwrap_or_else(|| vec!['E']);
    let roots: Vec<String> = drives.iter().map(|d| format!("{}:\\", d)).collect();
    let t_scan = Instant::now();
    let index = hl::scan_traversal(&roots, |_| {}).expect("建索引失败");
    let scan_ms = t_scan.elapsed().as_millis();
    eprintln!(
        "STARTUP scan={}ms entries={} indexMB={}",
        scan_ms,
        index.len(),
        index.stats().total_bytes / 1048576
    );

    // 第二个参数 = 启动即执行的查询（用于验证大结果集的表格渲染）
    let initial_query = std::env::args().nth(2).unwrap_or_default();

    let mut state = AppState {
        index: Arc::new(index),
        query: initial_query,
        sort_col: 0,
        sort_desc: false,
        hits: Vec::new(),
        total: 0,
        last_query_ms: 0.0,
        first_frame: true,
        t_main,
        frame_count: 0,
        fps_accum: 0.0,
    };
    if !state.query.is_empty() {
        state.run_query();
        eprintln!(
            "STARTUP initial_query={} total={} rows={} query_ms={:.1}",
            state.query, state.total, state.hits.len(), state.last_query_ms
        );
    }

    let options = eframe::NativeOptions {
        viewport: egui::ViewportBuilder::default()
            .with_inner_size([1180.0, 760.0])
            .with_min_inner_size([860.0, 520.0])
            .with_title("Hairline · 技术验证"),
        ..Default::default()
    };
    eframe::run_native(
        "Hairline",
        options,
        Box::new(|cc| {
            if let Ok(s) = std::env::var("SPIKE_SCALE") {
                if let Ok(v) = s.parse::<f32>() {
                    cc.egui_ctx.set_pixels_per_point(v);
                    eprintln!("SCALE pixels_per_point={v}");
                }
            }
            setup_fonts(&cc.egui_ctx);
            apply_style(&cc.egui_ctx);
            Ok(Box::new(state))
        }),
    )
}

/// egui 默认只带拉丁字形；不加载中文字体，中文全是方块。
fn setup_fonts(ctx: &egui::Context) {
    let mut fonts = egui::FontDefinitions::default();
    let candidates = [
        r"C:\Windows\Fonts\msyh.ttc",   // 微软雅黑
        r"C:\Windows\Fonts\msyhl.ttc",
        r"C:\Windows\Fonts\simhei.ttf", // 黑体
        r"C:\Windows\Fonts\simsun.ttc", // 宋体
    ];
    for path in candidates {
        if let Ok(bytes) = std::fs::read(path) {
            fonts
                .font_data
                .insert("cjk".to_owned(), egui::FontData::from_owned(bytes).into());
            for family in [egui::FontFamily::Proportional, egui::FontFamily::Monospace] {
                fonts
                    .families
                    .entry(family)
                    .or_default()
                    .insert(0, "cjk".to_owned());
                // 回退字体：CJK 字体缺 ▸ ▲ 之类符号，补一份符号字体在后面兜底

            }
            eprintln!("FONT loaded {path}");
            break;
        }
    }
    // 符号字体（▸ ▲ ▼ 等在 CJK 字体里可能缺失）
    if let Ok(bytes) = std::fs::read(r"C:\Windows\Fonts\seguisym.ttf") {
        fonts
            .font_data
            .insert("sym".to_owned(), egui::FontData::from_owned(bytes).into());
        for family in [egui::FontFamily::Proportional, egui::FontFamily::Monospace] {
            fonts.families.entry(family).or_default().push("sym".to_owned());
        }
        eprintln!("FONT loaded seguisym.ttf (fallback)");
    }
    ctx.set_fonts(fonts);
}

/// 对齐现有设计合约：浅灰底、单强调蓝、两级圆角。
fn apply_style(ctx: &egui::Context) {
    let mut style = (*ctx.style()).clone();
    style.spacing.item_spacing = egui::vec2(8.0, 8.0);
    style.spacing.button_padding = egui::vec2(10.0, 4.0);
    style.visuals.panel_fill = egui::Color32::from_rgb(246, 247, 249);
    style.visuals.window_fill = egui::Color32::from_rgb(255, 255, 255);
    style.visuals.widgets.noninteractive.bg_fill = egui::Color32::from_rgb(255, 255, 255);
    style.visuals.widgets.inactive.bg_fill = egui::Color32::from_rgb(255, 255, 255);
    style.visuals.widgets.inactive.bg_stroke =
        egui::Stroke::new(1.0, egui::Color32::from_rgb(228, 231, 236));
    style.visuals.widgets.inactive.rounding = egui::Rounding::same(8.0);
    style.visuals.widgets.hovered.rounding = egui::Rounding::same(8.0);
    style.visuals.selection.bg_fill = egui::Color32::from_rgb(237, 242, 254);
    style.visuals.selection.stroke = egui::Stroke::new(1.0, egui::Color32::from_rgb(47, 95, 227));
    style.visuals.widgets.active.bg_fill = egui::Color32::from_rgb(237, 242, 254);
    ctx.set_style(style);
}

struct AppState {
    index: Arc<hl::Index>,
    query: String,
    sort_col: usize,
    sort_desc: bool,
    hits: Vec<hl::Hit>,
    total: usize,
    last_query_ms: f64,
    first_frame: bool,
    t_main: Instant,
    frame_count: u64,
    fps_accum: f32,
}

impl AppState {
    fn sort_name(&self) -> String {
        let base = match self.sort_col {
            1 => "size",
            2 => "date-modified",
            3 => "path",
            _ => "name",
        };
        format!("{}-{}", base, if self.sort_desc { "desc" } else { "asc" })
    }

    fn run_query(&mut self) {
        let q = hl::Query {
            text: self.query.clone(),
            sort: self.sort_name(),
            limit: PAGE,
            ..Default::default()
        };
        let t0 = Instant::now();
        match self.index.search(&q) {
            Ok(r) => {
                self.total = r.total;
                self.hits = r.hits;
                self.last_query_ms = t0.elapsed().as_secs_f64() * 1000.0;
            }
            Err(_) => {
                self.hits.clear();
                self.total = 0;
            }
        }
    }
}

impl eframe::App for AppState {
    fn update(&mut self, ctx: &egui::Context, _frame: &mut eframe::Frame) {
        // 记录 IME / 文本输入事件：用于判断 winit 是否真的把组字过程送进 egui
        ctx.input(|i| {
            for e in &i.events {
                let d = format!("{:?}", e);
                if d.contains("Ime") || d.contains("Text") {
                    eprintln!("IME_EVENT {}", d.chars().take(160).collect::<String>());
                }
            }
        });

        // spike 专用：强制连续重绘，用于测量「2000 行结果集 + 滚动」下的帧率
        ctx.request_repaint();

        // 帧率采样：验证 2000 行结果集下是否仍然流畅
        self.frame_count += 1;
        self.fps_accum += ctx.input(|i| i.stable_dt.max(1e-6));
        if self.frame_count % 120 == 0 {
            eprintln!(
                "PERF frames={} avg_fps={:.0} rows={} total={}",
                self.frame_count,
                120.0 / self.fps_accum,
                self.hits.len(),
                self.total
            );
            self.fps_accum = 0.0;
        }
        if self.first_frame {
            self.first_frame = false;
            eprintln!(
                "STARTUP first_frame={}ms",
                self.t_main.elapsed().as_millis()
            );
        }

        egui::TopBottomPanel::top("top").show(ctx, |ui| {
            ui.add_space(8.0);
            ui.horizontal(|ui| {
                ui.label(egui::RichText::new("搜索").color(egui::Color32::from_rgb(91, 100, 114)));
                let edit = egui::TextEdit::singleline(&mut self.query)
                    .hint_text("搜索文件名… 多个词空格分隔")
                    .desired_width(f32::INFINITY)
                    .margin(egui::vec2(10.0, 8.0));
                let resp = ui.add(edit);
                if resp.changed() {
                    self.run_query();
                }
            });
            ui.add_space(4.0);
            ui.horizontal(|ui| {
                ui.label(
                    egui::RichText::new(format!(
                        "命中 {} · 已加载 {} · 查询 {:.1} ms",
                        self.total,
                        self.hits.len(),
                        self.last_query_ms
                    ))
                    .size(12.0)
                    .color(egui::Color32::from_rgb(91, 100, 114)),
                );
            });
            ui.add_space(8.0);
        });

        egui::CentralPanel::default().show(ctx, |ui| {
            let row_h = 26.0;
            let header_h = 30.0;
            let widths = [380.0, 90.0, 150.0];

            // 表头：点击排序
            ui.horizontal(|ui| {
                ui.set_height(header_h);
                let labels = ["名称", "大小", "修改时间", "所在路径"];
                for (i, label) in labels.iter().enumerate() {
                    let arrow = if i == self.sort_col {
                        if self.sort_desc { " ▼" } else { " ▲" }
                    } else {
                        ""
                    };
                    let w = widths.get(i).copied().unwrap_or(400.0);
                    let btn = ui.add_sized(
                        [w, header_h - 6.0],
                        egui::Button::new(
                            egui::RichText::new(format!("{}{}", label, arrow))
                                .size(12.0)
                                .color(egui::Color32::from_rgb(91, 100, 114)),
                        )
                        .frame(false),
                    );
                    if btn.clicked() {
                        if self.sort_col == i {
                            self.sort_desc = !self.sort_desc;
                        } else {
                            self.sort_col = i;
                            self.sort_desc = false;
                        }
                        self.run_query();
                    }
                }
            });
            ui.separator();

            // 虚拟化表格：只渲染可见行
            let n = self.hits.len();
            egui::ScrollArea::vertical()
                .auto_shrink([false, false])
                .show_rows(ui, row_h, n, |ui, range| {
                    for row in range {
                        let h = &self.hits[row];
                        let is_dir = h.is_folder;
                        let size = match h.size {
                            Some(s) if !is_dir => human(s),
                            _ => "-".to_string(),
                        };
                        let mtime = h
                            .date_modified
                            .map(fmt_time)
                            .unwrap_or_else(|| "-".to_string());

                        let (rect, resp) = ui.allocate_exact_size(
                            egui::vec2(ui.available_width(), row_h),
                            egui::Sense::click(),
                        );
                        if ui.is_rect_visible(rect) {
                            if resp.hovered() || resp.clicked() {
                                ui.painter().rect_filled(
                                    rect,
                                    0.0,
                                    egui::Color32::from_rgb(248, 250, 252),
                                );
                            }
                            let mut x = rect.left() + 8.0;
                            let y = rect.center().y;
                            let font = egui::FontId::proportional(12.5);
                            let color = egui::Color32::from_rgb(27, 31, 39);
                            let prefix = if is_dir { "▸ " } else { "  " };
                            let name = format!("{}{}", prefix, h.name);
                            let galley = ui.painter().layout_no_wrap(
                                clip(&name, 46),
                                font.clone(),
                                color,
                            );
                            ui.painter().galley(
                                egui::pos2(x, y - galley.size().y / 2.0),
                                galley,
                                color,
                            );
                            x += widths[0];
                            let g2 = ui.painter().layout_no_wrap(size, font.clone(), color);
                            ui.painter().galley(
                                egui::pos2(x, y - g2.size().y / 2.0),
                                g2,
                                color,
                            );
                            x += widths[1];
                            let g3 = ui.painter().layout_no_wrap(mtime, font.clone(), color);
                            ui.painter().galley(
                                egui::pos2(x, y - g3.size().y / 2.0),
                                g3,
                                color,
                            );
                            x += widths[2];
                            let gc = ui.painter().layout_no_wrap(
                                clip(&h.path, 60),
                                font,
                                egui::Color32::from_rgb(120, 128, 140),
                            );
                            ui.painter().galley(
                                egui::pos2(x, y - gc.size().y / 2.0),
                                gc,
                                egui::Color32::from_rgb(120, 128, 140),
                            );
                        }
                        resp.context_menu(|ui| {
                            if ui.button("打开").clicked() {
                                let _ = std::process::Command::new("cmd")
                                    .args(["/C", "start", "", &h.full_path])
                                    .spawn();
                                ui.close_menu();
                            }
                            if ui.button("打开所在文件夹并选中").clicked() {
                                let _ = std::process::Command::new("explorer.exe")
                                    .arg(format!("/select,{}", h.full_path))
                                    .spawn();
                                ui.close_menu();
                            }
                            if ui.button("复制完整路径").clicked() {
                                ui.output_mut(|o| o.copied_text = h.full_path.clone());
                                ui.close_menu();
                            }
                        });
                        if resp.double_clicked() {
                            let _ = std::process::Command::new("cmd")
                                .args(["/C", "start", "", &h.full_path])
                                .spawn();
                        }
                    }
                });
        });
    }
}

fn clip(s: &str, max_chars: usize) -> String {
    if s.chars().count() <= max_chars {
        return s.to_string();
    }
    let head: String = s.chars().take(max_chars.saturating_sub(1)).collect();
    format!("{}…", head)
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
    // 不引 chrono：用简单换算出本地日期
    let secs = ts.max(0) as u64;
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

/// Howard Hinnant 的 civil_from_days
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

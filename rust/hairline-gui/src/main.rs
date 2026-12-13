// GUI 子系统：双击不分配控制台窗口（调试日志仍可在重定向 stderr 时捕获）。
#![windows_subsystem = "windows"]

//! Hairline 主程序（C 阶段）：Rust + egui 界面，直连 hairline-core。

mod app;
mod theme;

use std::time::Instant;

use eframe::egui;

fn main() -> eframe::Result<()> {
    let t0 = Instant::now();

    // 命令行：hairline-gui [盘符，如 CE] ，默认全部固定盘
    let drives_arg = std::env::args().nth(1);
    let state = app::App::new(drives_arg, t0);

    let options = eframe::NativeOptions {
        viewport: egui::ViewportBuilder::default()
            .with_inner_size([1180.0, 760.0])
            .with_min_inner_size([900.0, 540.0])
            .with_title("Hairline"),
        ..Default::default()
    };

    eframe::run_native(
        "Hairline",
        options,
        Box::new(|cc| {
            setup_fonts(&cc.egui_ctx);
            setup_style(&cc.egui_ctx);
            Ok(Box::new(state))
        }),
    )
}

/// CJK 字体优先（中文），符号字体兜底（▸ ▲ 等在雅黑里缺失）。
fn setup_fonts(ctx: &egui::Context) {
    let mut fonts = egui::FontDefinitions::default();
    for path in [
        r"C:\Windows\Fonts\msyh.ttc",
        r"C:\Windows\Fonts\msyhl.ttc",
        r"C:\Windows\Fonts\simhei.ttf",
        r"C:\Windows\Fonts\simsun.ttc",
    ] {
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
            }
            break;
        }
    }
    if let Ok(bytes) = std::fs::read(r"C:\Windows\Fonts\seguisym.ttf") {
        fonts
            .font_data
            .insert("sym".to_owned(), egui::FontData::from_owned(bytes).into());
        for family in [egui::FontFamily::Proportional, egui::FontFamily::Monospace] {
            fonts.families.entry(family).or_default().push("sym".to_owned());
        }
    }
    ctx.set_fonts(fonts);
}

fn setup_style(ctx: &egui::Context) {
    let mut style = (*ctx.style()).clone();
    style.spacing.item_spacing = egui::vec2(theme::GAP_S, theme::GAP_S);
    style.spacing.button_padding = egui::vec2(10.0, 5.0);
    style.visuals.panel_fill = theme::BG;
    style.visuals.window_fill = theme::SURFACE;
    style.visuals.extreme_bg_color = theme::SURFACE;
    style.visuals.override_text_color = Some(theme::TEXT);
    style.visuals.selection.bg_fill = theme::ACCENT_SOFT;
    style.visuals.selection.stroke = egui::Stroke::new(1.0, theme::ACCENT);
    style.visuals.widgets.noninteractive.bg_stroke = theme::border();
    style.visuals.widgets.inactive.bg_fill = theme::SURFACE;
    style.visuals.widgets.inactive.bg_stroke = theme::border();
    style.visuals.widgets.inactive.rounding = theme::radius_l();
    style.visuals.widgets.hovered.bg_fill = theme::ROW_HOVER;
    style.visuals.widgets.hovered.bg_stroke = egui::Stroke::new(1.0, theme::BORDER);
    style.visuals.widgets.hovered.rounding = theme::radius_l();
    style.visuals.widgets.active.bg_fill = theme::ACCENT_SOFT;
    style.visuals.widgets.active.bg_stroke = egui::Stroke::new(1.0, theme::ACCENT);
    style.visuals.widgets.active.rounding = theme::radius_l();
    ctx.set_style(style);
}

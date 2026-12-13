//! 设计 token —— 与 DESIGN.md 保持一致（Linear 式工程极简）。
//!
//! 只允许从这里取色/取尺寸；新增硬编码颜色视为违约。

use egui::{Color32, Rounding, Stroke};

// 底色与表面
pub const BG: Color32 = Color32::from_rgb(0xF6, 0xF7, 0xF9);
pub const SURFACE: Color32 = Color32::from_rgb(0xFF, 0xFF, 0xFF);

// 文字三级
pub const TEXT: Color32 = Color32::from_rgb(0x1B, 0x1F, 0x27);
pub const TEXT_SECOND: Color32 = Color32::from_rgb(0x5B, 0x64, 0x72);
pub const TEXT_WEAK: Color32 = Color32::from_rgb(0x9A, 0xA1, 0xAC);

// 唯一强调色
pub const ACCENT: Color32 = Color32::from_rgb(0x2F, 0x5F, 0xE3);
pub const ACCENT_SOFT: Color32 = Color32::from_rgb(0xED, 0xF2, 0xFE);

// 线条
pub const BORDER: Color32 = Color32::from_rgb(0xE4, 0xE7, 0xEC);
pub const ROW_LINE: Color32 = Color32::from_rgb(0xF0, 0xF2, 0xF5);
pub const ROW_HOVER: Color32 = Color32::from_rgb(0xF8, 0xFA, 0xFC);

// 间距（8pt 栅格）
pub const GAP_XS: f32 = 4.0;
pub const GAP_S: f32 = 8.0;
pub const GAP_M: f32 = 12.0;
pub const GAP_L: f32 = 16.0;

// 形状：仅两种圆角
pub const RADIUS_L: u8 = 8;
pub const RADIUS_S: u8 = 4;

pub fn border() -> Stroke {
    Stroke::new(1.0, BORDER)
}

pub fn radius_l() -> Rounding {
    Rounding::same(RADIUS_L as f32)
}

pub fn radius_s() -> Rounding {
    Rounding::same(RADIUS_S as f32)
}

/// 字号阶梯：14（主输入/大）/ 13（正文）/ 12（元信息）
pub fn font_search() -> egui::FontId {
    egui::FontId::proportional(14.0)
}
pub fn font_body() -> egui::FontId {
    egui::FontId::proportional(13.0)
}
pub fn font_body_row() -> egui::FontId {
    egui::FontId::proportional(12.5)
}
pub fn font_meta() -> egui::FontId {
    egui::FontId::proportional(12.0)
}

/// 行高 / 表头高
pub const ROW_H: f32 = 28.0;
pub const HEADER_H: f32 = 32.0;

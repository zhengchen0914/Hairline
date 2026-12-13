//! A 阶段边界层：把 `hairline-core` 暴露给 Python。
//!
//! 设计纪律：本文件只做类型转换，不允许出现任何搜索/索引逻辑。
//! 边界数据一律走 JSON 字符串（`Query` / `SearchResult`），
//! 这套 wire format 在 B 阶段直接变成 IPC 协议、C 阶段变成进程内调用参数。

use pyo3::exceptions::PyRuntimeError;
use pyo3::prelude::*;

use hairline_core as hl;

fn to_pyerr(e: String) -> PyErr {
    PyRuntimeError::new_err(e)
}

#[pyclass]
pub struct Index {
    inner: hl::Index,
}

#[pymethods]
impl Index {
    #[new]
    fn new() -> Self {
        Index {
            inner: hl::Index::new(),
        }
    }

    /// 从 Python 侧扫描结果批量构建（名字、父下标、是否目录、大小、mtime、盘符）。
    #[allow(clippy::too_many_arguments)]
    fn build_bulk(
        &mut self,
        names: Vec<String>,
        parents: Vec<i32>,
        is_dir: Vec<bool>,
        sizes: Vec<i64>,
        mtimes: Vec<i64>,
        drives: Vec<String>,
    ) -> PyResult<()> {
        let n = names.len();
        if parents.len() != n
            || is_dir.len() != n
            || sizes.len() != n
            || mtimes.len() != n
            || drives.len() != n
        {
            return Err(PyRuntimeError::new_err("输入数组长度不一致"));
        }
        let mut idx = hl::Index::new();
        for i in 0..n {
            let d = drives[i].chars().next().unwrap_or('\0');
            idx.push(&names[i], parents[i], is_dir[i], sizes[i], mtimes[i], d);
        }
        self.inner = idx;
        Ok(())
    }

    /// 逐条追加（供未来 Rust 侧扫描直接喂）。
    fn push(
        &mut self,
        name: &str,
        parent: i64,
        is_dir: bool,
        size: i64,
        mtime: i64,
        drive: &str,
    ) -> PyResult<Option<u32>> {
        let d = drive.chars().next().unwrap_or('\0');
        Ok(self
            .inner
            .push(name, parent as i32, is_dir, size, mtime, d))
    }

    fn finish(&mut self, roots: Vec<String>, mode: u8) {
        self.inner.roots = roots;
        self.inner.mode = mode;
    }

    /// 目录遍历扫描（无需管理员）。progress 可选：可调用对象，接收状态字符串。
    #[pyo3(signature = (roots, progress=None))]
    fn scan_traversal(
        &mut self,
        py: Python<'_>,
        roots: Vec<String>,
        progress: Option<Py<PyAny>>,
    ) -> PyResult<()> {
        let res = py.allow_threads(|| {
            hl::scan_traversal(&roots, |msg| {
                if let Some(cb) = &progress {
                    Python::with_gil(|py| {
                        let _ = cb.call1(py, (msg,));
                    });
                }
            })
        });
        self.inner = res.map_err(to_pyerr)?;
        Ok(())
    }

    /// MFT 直读扫描（需要管理员）。失败时返回错误，调用方可回退遍历。
    #[pyo3(signature = (drives, progress=None))]
    fn scan_mft(
        &mut self,
        py: Python<'_>,
        drives: Vec<String>,
        progress: Option<Py<PyAny>>,
    ) -> PyResult<()> {
        let letters: Vec<char> = drives
            .iter()
            .filter_map(|d| d.chars().next())
            .map(|c| c.to_ascii_uppercase())
            .collect();
        let res = py.allow_threads(|| {
            hl::scan_mft(&letters, |msg| {
                if let Some(cb) = &progress {
                    Python::with_gil(|py| {
                        let _ = cb.call1(py, (msg,));
                    });
                }
            })
        });
        self.inner = res.map_err(to_pyerr)?;
        Ok(())
    }

    /// 执行查询：入参/出参都是 JSON，对应 hl::Query / hl::SearchResult。
    fn search_json(&self, q_json: &str) -> PyResult<String> {
        let q: hl::Query = serde_json::from_str(q_json).map_err(|e| to_pyerr(e.to_string()))?;
        let r = self.inner.search(&q).map_err(to_pyerr)?;
        serde_json::to_string(&r).map_err(|e| to_pyerr(e.to_string()))
    }

    fn save(&self, path: &str) -> PyResult<u64> {
        hl::save(&self.inner, std::path::Path::new(path)).map_err(|e| to_pyerr(e.to_string()))
    }

    /// 返回 true 表示加载成功；false 表示文件不存在或格式不符（调用方回退重建）。
    fn load(&mut self, path: &str) -> PyResult<bool> {
        let p = std::path::Path::new(path);
        if !p.is_file() {
            return Ok(false);
        }
        match hl::load(p) {
            Ok(idx) => {
                self.inner = idx;
                Ok(true)
            }
            Err(_) => Ok(false),
        }
    }

    fn stats_json(&self) -> PyResult<String> {
        serde_json::to_string(&self.inner.stats()).map_err(|e| to_pyerr(e.to_string()))
    }

    fn __len__(&self) -> usize {
        self.inner.len()
    }

    fn full_path(&self, i: u32) -> String {
        self.inner.full_path(i)
    }
}

#[pymodule]
#[pyo3(name = "hairline_core")]
fn hairline_module(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<Index>()?;
    m.add("__version__", env!("CARGO_PKG_VERSION"))?;
    m.add_function(wrap_pyfunction!(is_admin, m)?)?;
    m.add_function(wrap_pyfunction!(ready_drives, m)?)?;
    m.add_function(wrap_pyfunction!(enable_privileges, m)?)?;
    Ok(())
}

#[pyfunction]
fn is_admin() -> bool {
    hl::is_admin()
}

#[pyfunction]
fn ready_drives() -> Vec<String> {
    hl::ready_drives().iter().map(|c| c.to_string()).collect()
}

#[pyfunction]
fn enable_privileges() -> bool {
    hl::enable_volume_privileges()
}

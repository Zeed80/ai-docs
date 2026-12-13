//! PyO3 native extension module `aidocs_fastcore` for AI Docs.

pub mod cad_kernel_fast;
pub mod normalize;
pub mod pii_vault;
pub mod tabular;
pub mod upd_xml;
pub mod wasm_host;

use pyo3::exceptions::{PyRuntimeError, PyValueError};
use pyo3::prelude::*;

// ── Package R1: Normalization & Canonical Matching ───────────────────────────

#[pyfunction]
fn company_core_name(name: &str) -> String {
    normalize::company_core_name(name)
}

#[pyfunction]
fn canonical_normalize(text: &str) -> String {
    normalize::canonical_normalize(text)
}

#[pyfunction]
fn canonical_score_pair(entry_text: &str, canonical_name: &str, aliases: Vec<String>) -> f64 {
    normalize::canonical_score_pair(entry_text, canonical_name, &aliases)
}

#[pyfunction]
#[pyo3(signature = (entry_text, candidates, auto_threshold = 0.75, review_threshold = 0.5))]
fn canonical_best_match(
    py: Python<'_>,
    entry_text: &str,
    candidates: Vec<(String, String, Vec<String>)>,
    auto_threshold: f64,
    review_threshold: f64,
) -> normalize::MatchResult {
    let entry = entry_text.to_string();
    py.allow_threads(move || {
        normalize::canonical_best_match(&entry, &candidates, auto_threshold, review_threshold)
    })
}

#[pyfunction]
#[pyo3(signature = (entries, candidates, auto_threshold = 0.75, review_threshold = 0.5))]
fn canonical_batch_match(
    py: Python<'_>,
    entries: Vec<String>,
    candidates: Vec<(String, String, Vec<String>)>,
    auto_threshold: f64,
    review_threshold: f64,
) -> Vec<normalize::MatchResult> {
    py.allow_threads(move || {
        normalize::canonical_batch_match(&entries, &candidates, auto_threshold, review_threshold)
    })
}

// ── Package R1: Tabular & FNS UPD XML ────────────────────────────────────────

#[pyfunction]
#[pyo3(signature = (data, sheet = None, max_rows_per_sheet = 500))]
fn read_spreadsheet_preview(
    py: Python<'_>,
    data: &[u8],
    sheet: Option<String>,
    max_rows_per_sheet: usize,
) -> PyResult<(String, usize, Vec<String>)> {
    let owned = data.to_vec();
    py.allow_threads(move || {
        tabular::read_spreadsheet_preview(&owned, sheet.as_deref(), max_rows_per_sheet)
    })
    .map_err(PyValueError::new_err)
}

#[pyfunction]
#[pyo3(signature = (data, sheet = None, offset = 0, limit = 5000))]
fn read_spreadsheet_rows(
    py: Python<'_>,
    data: &[u8],
    sheet: Option<String>,
    offset: usize,
    limit: usize,
) -> PyResult<(Vec<String>, Vec<Vec<String>>, usize)> {
    let owned = data.to_vec();
    py.allow_threads(move || {
        tabular::read_spreadsheet_rows(&owned, sheet.as_deref(), offset, limit)
    })
    .map_err(PyValueError::new_err)
}

#[pyfunction]
#[pyo3(signature = (data, ext = ".csv", max_rows = 500))]
fn read_csv_preview(
    py: Python<'_>,
    data: &[u8],
    ext: &str,
    max_rows: usize,
) -> PyResult<(String, usize, String)> {
    let owned = data.to_vec();
    let ext_owned = ext.to_string();
    py.allow_threads(move || tabular::read_csv_preview(&owned, &ext_owned, max_rows))
        .map_err(PyValueError::new_err)
}

#[pyfunction]
fn build_xlsx_bytes(py: Python<'_>, sheets_json: &str) -> PyResult<Vec<u8>> {
    let owned = sheets_json.to_string();
    py.allow_threads(move || tabular::build_xlsx_bytes(&owned))
        .map_err(PyValueError::new_err)
}

#[pyfunction]
fn parse_fns_upd_xml(py: Python<'_>, data: &[u8]) -> PyResult<Option<String>> {
    let owned = data.to_vec();
    py.allow_threads(move || upd_xml::parse_fns_upd_xml(&owned))
        .map_err(PyValueError::new_err)
}

// ── Package R2: Reversible PII Turn Vault ────────────────────────────────────

#[pyclass]
struct PiiStreamDetokenizer {
    inner: pii_vault::PiiStreamDetokenizerCore,
}

#[pymethods]
impl PiiStreamDetokenizer {
    fn feed(&mut self, chunk: &str) -> String {
        self.inner.feed(chunk)
    }

    fn flush(&mut self) -> String {
        self.inner.flush()
    }
}

#[pyclass]
struct PiiTurnVault {
    inner: pii_vault::PiiTurnVaultCore,
}

#[pymethods]
impl PiiTurnVault {
    #[new]
    #[pyo3(signature = (custom_terms = None))]
    fn new(custom_terms: Option<Vec<(String, String)>>) -> Self {
        Self {
            inner: pii_vault::PiiTurnVaultCore::new(custom_terms.unwrap_or_default()),
        }
    }

    fn tokenize(&mut self, text: &str) -> String {
        self.inner.tokenize(text)
    }

    fn detokenize(&self, text: &str) -> String {
        self.inner.detokenize(text)
    }

    fn mapping_size(&self) -> usize {
        self.inner.mapping_size()
    }

    fn token_map(&self) -> std::collections::HashMap<String, String> {
        self.inner.token_map()
    }

    fn export_json(&self) -> PyResult<String> {
        self.inner.export_json().map_err(PyValueError::new_err)
    }

    #[staticmethod]
    fn from_json(json_str: &str) -> PyResult<Self> {
        let inner =
            pii_vault::PiiTurnVaultCore::from_json(json_str).map_err(PyValueError::new_err)?;
        Ok(Self { inner })
    }

    fn new_stream_detokenizer(&self) -> PiiStreamDetokenizer {
        PiiStreamDetokenizer {
            inner: self.inner.new_stream_detokenizer(),
        }
    }
}

#[pyfunction]
fn is_valid_russian_inn(digits: &str) -> bool {
    pii_vault::is_valid_russian_inn(digits)
}

// ── Package R3b: Deterministic WASM Plugin Sandbox ───────────────────────────

#[pyfunction]
fn compile_wat_to_wasm(wat_source: &str) -> PyResult<Vec<u8>> {
    wasm_host::compile_wat_to_wasm(wat_source).map_err(PyValueError::new_err)
}

#[pyfunction]
#[pyo3(signature = (wasm_bytes, input_json, fuel_limit = 50_000_000, max_memory_bytes = 16_777_216))]
fn execute_wasm_plugin(
    py: Python<'_>,
    wasm_bytes: &[u8],
    input_json: &str,
    fuel_limit: u64,
    max_memory_bytes: usize,
) -> PyResult<String> {
    let owned_wasm = wasm_bytes.to_vec();
    let owned_in = input_json.to_string();
    py.allow_threads(move || {
        wasm_host::execute_wasm_plugin(&owned_wasm, &owned_in, fuel_limit, max_memory_bytes)
    })
    .map_err(PyRuntimeError::new_err)
}

// ── Package R5-CAD: Geometry, Nominal Snapping & 2D Constraint Solver ───────

#[pyfunction]
#[pyo3(signature = (values, labels, tolerance, overall = None, chain = false))]
fn cad_snap_nominal_axis(
    py: Python<'_>,
    values: Vec<f64>,
    labels: Vec<f64>,
    tolerance: f64,
    overall: Option<f64>,
    chain: bool,
) -> Vec<(f64, f64)> {
    py.allow_threads(move || {
        cad_kernel_fast::snap_nominal_axis(&values, &labels, tolerance, overall, chain)
    })
}

#[pyfunction]
#[pyo3(signature = (value, diameters, share = 0.03))]
fn cad_snap_nominal_diameter(value: f64, diameters: Vec<f64>, share: f64) -> f64 {
    cad_kernel_fast::snap_nominal_diameter(value, &diameters, share)
}

#[pyfunction]
fn cad_sketch_contour_metrics(py: Python<'_>, sketch_json: &str) -> PyResult<(f64, f64, f64, bool)> {
    let owned = sketch_json.to_string();
    py.allow_threads(move || cad_kernel_fast::sketch_contour_metrics(&owned))
        .map_err(PyValueError::new_err)
}

#[pyfunction]
#[pyo3(signature = (entities_json, constraints_json, parameters_json, max_nfev = 200))]
fn cad_solve_sketch_constraints(
    py: Python<'_>,
    entities_json: &str,
    constraints_json: &str,
    parameters_json: &str,
    max_nfev: usize,
) -> PyResult<String> {
    let e = entities_json.to_string();
    let c = constraints_json.to_string();
    let p = parameters_json.to_string();
    py.allow_threads(move || {
        cad_kernel_fast::solve_sketch_constraints_json(&e, &c, &p, max_nfev)
    })
    .map_err(PyValueError::new_err)
}

#[pyfunction]
fn cad_analyze_sketch_constraints(
    py: Python<'_>,
    entities_json: &str,
    constraints_json: &str,
    parameters_json: &str,
) -> PyResult<String> {
    let e = entities_json.to_string();
    let c = constraints_json.to_string();
    let p = parameters_json.to_string();
    py.allow_threads(move || cad_kernel_fast::analyze_sketch_constraints_json(&e, &c, &p))
        .map_err(PyValueError::new_err)
}

#[pymodule]
fn aidocs_fastcore(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(company_core_name, m)?)?;
    m.add_function(wrap_pyfunction!(canonical_normalize, m)?)?;
    m.add_function(wrap_pyfunction!(canonical_score_pair, m)?)?;
    m.add_function(wrap_pyfunction!(canonical_best_match, m)?)?;
    m.add_function(wrap_pyfunction!(canonical_batch_match, m)?)?;
    m.add_function(wrap_pyfunction!(read_spreadsheet_preview, m)?)?;
    m.add_function(wrap_pyfunction!(read_spreadsheet_rows, m)?)?;
    m.add_function(wrap_pyfunction!(read_csv_preview, m)?)?;
    m.add_function(wrap_pyfunction!(build_xlsx_bytes, m)?)?;
    m.add_function(wrap_pyfunction!(parse_fns_upd_xml, m)?)?;
    m.add_function(wrap_pyfunction!(is_valid_russian_inn, m)?)?;
    m.add_function(wrap_pyfunction!(compile_wat_to_wasm, m)?)?;
    m.add_function(wrap_pyfunction!(execute_wasm_plugin, m)?)?;
    m.add_function(wrap_pyfunction!(cad_snap_nominal_axis, m)?)?;
    m.add_function(wrap_pyfunction!(cad_snap_nominal_diameter, m)?)?;
    m.add_function(wrap_pyfunction!(cad_sketch_contour_metrics, m)?)?;
    m.add_function(wrap_pyfunction!(cad_solve_sketch_constraints, m)?)?;
    m.add_function(wrap_pyfunction!(cad_analyze_sketch_constraints, m)?)?;
    m.add_class::<PiiTurnVault>()?;
    m.add_class::<PiiStreamDetokenizer>()?;
    Ok(())
}

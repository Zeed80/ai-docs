//! High-speed spreadsheet (`.xlsx`, `.xlsm`, `.xls`, `.xlsb`, `.ods`) and CSV/TSV I/O.
//!
//! Uses `calamine` for streaming workbook reading, `rust_xlsxwriter` for styled
//! `.xlsx` generation, and `csv` + `encoding_rs` for UTF-8 / Windows-1251 CSV reading.

use std::io::Cursor;

use calamine::{open_workbook_auto_from_rs, Data, Reader};
use rust_xlsxwriter::{Color, Format, FormatAlign, Workbook};
use serde::Deserialize;

fn format_cell(cell: &Data) -> String {
    match cell {
        Data::Empty => String::new(),
        Data::String(s) => s.trim().to_string(),
        Data::Int(i) => i.to_string(),
        Data::Float(f) => {
            if f.fract() == 0.0 && f.abs() < 1e15 {
                format!("{}", *f as i64)
            } else {
                f.to_string()
            }
        }
        Data::Bool(b) => {
            if *b {
                "True".to_string()
            } else {
                "False".to_string()
            }
        }
        Data::DateTime(dt) => dt.to_string(),
        Data::DateTimeIso(s) | Data::DurationIso(s) => s.trim().to_string(),
        Data::Error(e) => format!("{e:?}"),
    }
}

/// Read a formatted preview of an Excel/ODS workbook compatible with
/// `universal_file_reader._read_excel` and `parsers/registry._parse_xlsx`.
pub fn read_spreadsheet_preview(
    data: &[u8],
    sheet: Option<&str>,
    max_rows_per_sheet: usize,
) -> Result<(String, usize, Vec<String>), String> {
    let cursor = Cursor::new(data);
    let mut wb = open_workbook_auto_from_rs(cursor).map_err(|e| format!("calamine open: {e}"))?;
    let names: Vec<String> = wb.sheet_names().to_vec();
    let target_names: Vec<String> = match sheet {
        Some(s) if names.iter().any(|n| n == s) => vec![s.to_string()],
        _ => names.clone(),
    };

    let mut sections: Vec<String> = vec![format!("Листы Excel: {}", names.join(", "))];
    for name in &target_names {
        let range = wb
            .worksheet_range(name)
            .map_err(|e| format!("calamine sheet {name}: {e}"))?;
        let mut rows_out: Vec<String> = Vec::new();
        let mut total_rows: usize = 0;

        for row in range.rows() {
            total_rows += 1;
            if total_rows <= max_rows_per_sheet {
                let vals: Vec<String> = row.iter().map(format_cell).collect();
                if vals.iter().any(|v| !v.is_empty()) {
                    rows_out.push(vals.join(" | "));
                }
            }
        }

        let header = format!("\n## Лист: {name} (строк: {total_rows})");
        if total_rows > max_rows_per_sheet {
            rows_out.push(format!(
                "... (показано {max_rows_per_sheet} из {total_rows} строк; для полной обработки используй workbench.run_python)"
            ));
        }
        sections.push(format!("{header}\n{}", rows_out.join("\n")));
    }

    Ok((sections.join("\n\n").trim().to_string(), names.len(), names))
}

/// Read paginated raw rows from a workbook sheet for high-throughput price list ingestion.
pub fn read_spreadsheet_rows(
    data: &[u8],
    sheet: Option<&str>,
    offset: usize,
    limit: usize,
) -> Result<(Vec<String>, Vec<Vec<String>>, usize), String> {
    let cursor = Cursor::new(data);
    let mut wb = open_workbook_auto_from_rs(cursor).map_err(|e| format!("calamine open: {e}"))?;
    let names: Vec<String> = wb.sheet_names().to_vec();
    let target = match sheet {
        Some(s) if names.iter().any(|n| n == s) => s.to_string(),
        _ => names
            .first()
            .cloned()
            .ok_or_else(|| "workbook has no sheets".to_string())?,
    };
    let range = wb
        .worksheet_range(&target)
        .map_err(|e| format!("calamine sheet {target}: {e}"))?;

    let mut total_rows = 0usize;
    let mut out: Vec<Vec<String>> = Vec::with_capacity(limit.min(4096));
    for (idx, row) in range.rows().enumerate() {
        total_rows += 1;
        if idx >= offset && out.len() < limit {
            out.push(row.iter().map(format_cell).collect());
        }
    }
    Ok((names, out, total_rows))
}

fn decode_text_bytes(data: &[u8]) -> String {
    let raw = data.strip_prefix(&[0xEF, 0xBB, 0xBF]).unwrap_or(data);
    if let Ok(s) = std::str::from_utf8(raw) {
        return s.to_string();
    }
    let (decoded, _, _) = encoding_rs::WINDOWS_1251.decode(raw);
    decoded.into_owned()
}

/// Read a CSV/TSV preview with UTF-8 / Windows-1251 auto-decoding and delimiter detection.
pub fn read_csv_preview(
    data: &[u8],
    ext: &str,
    max_rows: usize,
) -> Result<(String, usize, String), String> {
    let decoded = decode_text_bytes(data);
    let delimiter_byte: u8 = if ext.eq_ignore_ascii_case(".tsv") {
        b'\t'
    } else {
        let semicolons = decoded.matches(';').count();
        let commas = decoded.matches(',').count();
        if semicolons > commas {
            b';'
        } else {
            b','
        }
    };
    let delim_str = (delimiter_byte as char).to_string();

    let mut rdr = csv::ReaderBuilder::new()
        .has_headers(false)
        .flexible(true)
        .delimiter(delimiter_byte)
        .from_reader(decoded.as_bytes());

    let mut lines: Vec<String> = Vec::new();
    let mut total_rows = 0usize;
    for rec_res in rdr.records() {
        let rec = rec_res.map_err(|e| format!("csv parse: {e}"))?;
        total_rows += 1;
        if total_rows <= max_rows {
            let vals: Vec<&str> = rec.iter().map(str::trim).collect();
            if vals.iter().any(|v| !v.is_empty()) {
                lines.push(vals.join(" | "));
            }
        }
    }
    if total_rows > max_rows {
        lines.push(format!(
            "... (показано {max_rows} из {total_rows} строк; для полной обработки используй workbench.run_python)"
        ));
    }
    let text = format!(
        "CSV/TSV таблица (всего строк: {total_rows}, разделитель '{delim_str}'):\n{}",
        lines.join("\n")
    );
    Ok((text, total_rows, delim_str))
}

#[derive(Debug, Deserialize)]
struct SheetSpec {
    #[serde(default)]
    name: String,
    #[serde(default)]
    columns: Vec<String>,
    #[serde(default)]
    rows: Vec<serde_json::Value>,
}

fn sanitize_sheet_name(raw: &str, idx: usize) -> String {
    let cleaned: String = raw
        .trim()
        .chars()
        .map(|c| match c {
            ':' | '\\' | '/' | '?' | '*' | '[' | ']' => '_',
            _ => c,
        })
        .take(31)
        .collect();
    if cleaned.is_empty() {
        format!("Sheet{}", idx + 1)
    } else {
        cleaned
    }
}

/// Generate a styled `.xlsx` workbook from a JSON array of sheet specs.
/// Matches the visual styling of `workbench_files._build_xlsx`.
pub fn build_xlsx_bytes(sheets_json: &str) -> Result<Vec<u8>, String> {
    let specs: Vec<SheetSpec> =
        serde_json::from_str(sheets_json).map_err(|e| format!("invalid sheets_json: {e}"))?;

    let mut workbook = Workbook::new();
    let header_fmt = Format::new()
        .set_bold()
        .set_font_color(Color::White)
        .set_background_color(Color::RGB(0x1E3A5F))
        .set_align(FormatAlign::Center)
        .set_align(FormatAlign::VerticalCenter)
        .set_text_wrap();
    let body_fmt = Format::new()
        .set_align(FormatAlign::Top)
        .set_text_wrap();

    let mut used_names: Vec<String> = Vec::with_capacity(specs.len());

    for (s_idx, spec) in specs.iter().enumerate() {
        let mut sheet_name = sanitize_sheet_name(
            if spec.name.is_empty() {
                "Данные"
            } else {
                &spec.name
            },
            s_idx,
        );
        // Ensure uniqueness across sheets in the same workbook.
        if used_names.iter().any(|n| n.eq_ignore_ascii_case(&sheet_name)) {
            let suffix = format!("_{}", s_idx + 1);
            let max_prefix = 31usize.saturating_sub(suffix.len());
            let prefix: String = sheet_name.chars().take(max_prefix).collect();
            sheet_name = format!("{prefix}{suffix}");
        }
        used_names.push(sheet_name.clone());

        let ws = workbook.add_worksheet();
        ws.set_name(&sheet_name)
            .map_err(|e| format!("sheet name error: {e}"))?;

        let mut columns: Vec<String> = spec.columns.clone();
        if columns.is_empty() {
            if let Some(serde_json::Value::Object(map)) = spec.rows.first() {
                columns = map.keys().cloned().collect();
            }
        }

        let mut col_widths: Vec<f64> = vec![10.0; columns.len()];
        let mut start_row: u32 = 0;

        if !columns.is_empty() {
            for (c_idx, col_name) in columns.iter().enumerate() {
                ws.write_string_with_format(0, c_idx as u16, col_name, &header_fmt)
                    .map_err(|e| format!("write header: {e}"))?;
                let w = (col_name.chars().count() + 4).clamp(12, 48) as f64;
                col_widths[c_idx] = w;
            }
            ws.set_freeze_panes(1, 0)
                .map_err(|e| format!("freeze panes: {e}"))?;
            start_row = 1;
        }

        for (r_offset, row_val) in spec.rows.iter().enumerate() {
            let r_num = start_row + r_offset as u32;
            let cells: Vec<serde_json::Value> = match row_val {
                serde_json::Value::Object(map) => columns
                    .iter()
                    .map(|c| map.get(c).cloned().unwrap_or(serde_json::Value::Null))
                    .collect(),
                serde_json::Value::Array(arr) => arr.clone(),
                other => vec![other.clone()],
            };

            if cells.len() > col_widths.len() {
                col_widths.resize(cells.len(), 10.0);
            }

            for (c_idx, val) in cells.iter().enumerate() {
                let col_u16 = c_idx as u16;
                let display_len = match val {
                    serde_json::Value::Null => {
                        ws.write_string_with_format(r_num, col_u16, "", &body_fmt)
                            .map_err(|e| format!("write cell: {e}"))?;
                        0
                    }
                    serde_json::Value::Bool(b) => {
                        ws.write_boolean_with_format(r_num, col_u16, *b, &body_fmt)
                            .map_err(|e| format!("write cell: {e}"))?;
                        5
                    }
                    serde_json::Value::Number(n) => {
                        if let Some(f) = n.as_f64() {
                            ws.write_number_with_format(r_num, col_u16, f, &body_fmt)
                                .map_err(|e| format!("write cell: {e}"))?;
                        } else {
                            let s = n.to_string();
                            ws.write_string_with_format(r_num, col_u16, &s, &body_fmt)
                                .map_err(|e| format!("write cell: {e}"))?;
                        }
                        n.to_string().chars().count()
                    }
                    serde_json::Value::String(s) => {
                        ws.write_string_with_format(r_num, col_u16, s, &body_fmt)
                            .map_err(|e| format!("write cell: {e}"))?;
                        s.chars().count()
                    }
                    other => {
                        let s = other.to_string();
                        ws.write_string_with_format(r_num, col_u16, &s, &body_fmt)
                            .map_err(|e| format!("write cell: {e}"))?;
                        s.chars().count()
                    }
                };
                let w = (display_len + 3).min(55) as f64;
                if w > col_widths[c_idx] {
                    col_widths[c_idx] = w;
                }
            }
        }

        for (c_idx, width) in col_widths.iter().enumerate() {
            ws.set_column_width(c_idx as u16, *width)
                .map_err(|e| format!("set width: {e}"))?;
        }
    }

    workbook
        .save_to_buffer()
        .map_err(|e| format!("save xlsx: {e}"))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_xlsx_build_and_read_roundtrip() {
        let json = r#"[
            {
                "name": "Спецификация",
                "columns": ["Артикул", "Наименование", "Кол-во", "Цена"],
                "rows": [
                    ["FR-12", "Фреза концевая Ø12", 10, 1450.5],
                    ["SV-08", "Сверло спиральное 8мм", 25, 320]
                ]
            }
        ]"#;
        let bytes = build_xlsx_bytes(json).expect("build xlsx");
        assert!(bytes.starts_with(b"PK"));

        let (text, count, sheets) =
            read_spreadsheet_preview(&bytes, None, 100).expect("read xlsx");
        assert_eq!(count, 1);
        assert_eq!(sheets, vec!["Спецификация"]);
        assert!(text.contains("Фреза концевая Ø12"));
        assert!(text.contains("1450.5"));

        let (_, rows, total) = read_spreadsheet_rows(&bytes, None, 1, 10).expect("read rows");
        assert_eq!(total, 3);
        assert_eq!(rows.len(), 2);
        assert_eq!(rows[0][0], "FR-12");
        assert_eq!(rows[0][2], "10");
    }

    #[test]
    fn test_csv_cp1251_and_semicolon_detection() {
        let (encoded, _, _) = encoding_rs::WINDOWS_1251
            .encode("Артикул;Наименование;Цена\nA-1;Болт М12;15.5\n");
        let (text, total, delim) = read_csv_preview(&encoded, ".csv", 50).expect("read csv");
        assert_eq!(total, 2);
        assert_eq!(delim, ";");
        assert!(text.contains("Болт М12"));
    }
}

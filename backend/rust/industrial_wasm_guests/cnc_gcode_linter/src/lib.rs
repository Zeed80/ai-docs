use serde::{Deserialize, Serialize};
use std::collections::BTreeSet;

#[derive(Deserialize)]
struct Input {
    gcode: String,
    #[serde(default)]
    safe_z_mm: f64,
}

#[derive(Serialize)]
struct BoundingBox {
    x_min: f64,
    x_max: f64,
    y_min: f64,
    y_max: f64,
    z_min: f64,
    z_max: f64,
}

#[derive(Serialize)]
struct Diagnostic {
    line: usize,
    code: &'static str,
    message: String,
}

#[derive(Serialize)]
struct OkOut {
    ok: bool,
    valid: bool,
    line_count: usize,
    tools_used: Vec<String>,
    bounding_box_mm: BoundingBox,
    estimated_cutting_time_sec: f64,
    errors: Vec<Diagnostic>,
    warnings: Vec<Diagnostic>,
}

#[derive(Serialize)]
struct ErrorOut {
    ok: bool,
    error: String,
}

#[no_mangle]
pub extern "C" fn alloc(len: i32) -> i32 {
    if len < 0 {
        return -1;
    }
    let cap = (len as usize).max(1);
    let mut buf = Vec::<u8>::with_capacity(cap);
    let ptr = buf.as_mut_ptr();
    std::mem::forget(buf);
    ptr as usize as i32
}

#[no_mangle]
pub extern "C" fn run(ptr: i32, len: i32) -> i64 {
    let input_bytes: &[u8] = if ptr > 0 && len > 0 {
        unsafe { std::slice::from_raw_parts(ptr as usize as *const u8, len as usize) }
    } else {
        &[]
    };
    let out_bytes = match std::str::from_utf8(input_bytes) {
        Ok(s) => handle_json(s).into_bytes(),
        Err(e) => encode_err(&format!("invalid utf-8 input: {e}")).into_bytes(),
    };
    let leaked = out_bytes.into_boxed_slice();
    let out_ptr = leaked.as_ptr() as usize as u32 as u64;
    let out_len = leaked.len() as u32 as u64;
    std::mem::forget(leaked);
    ((out_ptr << 32) | out_len) as i64
}

fn encode_err(msg: &str) -> String {
    serde_json::to_string(&ErrorOut {
        ok: false,
        error: msg.to_string(),
    })
    .unwrap_or_else(|_| "{\"ok\":false,\"error\":\"serialization_failed\"}".to_string())
}

fn round3(v: f64) -> f64 {
    (v * 1000.0).round() / 1000.0
}

fn round2(v: f64) -> f64 {
    (v * 100.0).round() / 100.0
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum MotionMode {
    None,
    Rapid,
    Linear,
    ArcCw,
    ArcCcw,
}

fn strip_comments(line: &str) -> String {
    let mut out = String::with_capacity(line.len());
    let mut in_parens = false;
    for ch in line.chars() {
        if in_parens {
            if ch == ')' {
                in_parens = false;
            }
            continue;
        }
        if ch == ';' {
            break;
        }
        if ch == '(' {
            in_parens = true;
            continue;
        }
        out.push(ch);
    }
    out
}

fn tokenize_words(code: &str) -> Vec<(char, String)> {
    let mut words = Vec::new();
    let bytes = code.as_bytes();
    let mut i = 0;
    while i < bytes.len() {
        let ch = bytes[i] as char;
        if ch.is_ascii_alphabetic() {
            let letter = ch.to_ascii_uppercase();
            i += 1;
            let start = i;
            if i < bytes.len() && (bytes[i] == b'+' || bytes[i] == b'-') {
                i += 1;
            }
            while i < bytes.len() && (bytes[i].is_ascii_digit() || bytes[i] == b'.') {
                i += 1;
            }
            if i > start {
                words.push((letter, code[start..i].to_string()));
            }
        } else {
            i += 1;
        }
    }
    words
}

struct AxisTracker {
    min: Option<f64>,
    max: Option<f64>,
}

impl AxisTracker {
    fn new() -> Self {
        Self {
            min: None,
            max: None,
        }
    }
    fn record(&mut self, v: f64) {
        self.min = Some(self.min.map_or(v, |m| m.min(v)));
        self.max = Some(self.max.map_or(v, |m| m.max(v)));
    }
    fn bounds(&self) -> (f64, f64) {
        (round3(self.min.unwrap_or(0.0)), round3(self.max.unwrap_or(0.0)))
    }
}

fn handle_json(raw: &str) -> String {
    let input: Input = match serde_json::from_str(raw) {
        Ok(v) => v,
        Err(e) => return encode_err(&format!("invalid input JSON: {e}")),
    };

    if !input.safe_z_mm.is_finite() {
        return encode_err("safe_z_mm must be finite");
    }
    if input.gcode.trim().is_empty() {
        return encode_err("gcode must not be empty");
    }

    let lines: Vec<&str> = input.gcode.lines().collect();
    let line_count = lines.len();

    let mut motion = MotionMode::None;
    let mut incremental = false; // G90 default
    let mut spindle_on = false;
    let mut feed_mm_min = 0.0_f64;
    let mut has_program_end = false;

    let mut x_pos = 0.0_f64;
    let mut y_pos = 0.0_f64;
    let mut z_pos = input.safe_z_mm;
    let mut prev_z_known = false;

    let mut x_track = AxisTracker::new();
    let mut y_track = AxisTracker::new();
    let mut z_track = AxisTracker::new();

    let mut tools_seen = BTreeSet::new();
    let mut tools_used: Vec<String> = Vec::new();
    let mut errors: Vec<Diagnostic> = Vec::new();
    let mut warnings: Vec<Diagnostic> = Vec::new();
    let mut cutting_time_sec = 0.0_f64;

    for (idx, raw_line) in lines.iter().enumerate() {
        let line_no = idx + 1;
        let stripped = strip_comments(raw_line);
        let trimmed = stripped.trim();
        if trimmed.is_empty() || trimmed.starts_with('%') || trimmed.starts_with('O') && trimmed[1..].chars().all(|c| c.is_ascii_digit()) {
            continue;
        }

        let words = tokenize_words(trimmed);
        if words.is_empty() {
            continue;
        }

        let mut is_machine_home = false;
        let mut cmd_x: Option<f64> = None;
        let mut cmd_y: Option<f64> = None;
        let mut cmd_z: Option<f64> = None;
        let mut has_arc_param = false;

        for (letter, num_str) in &words {
            match *letter {
                'N' => {} // block number
                'G' => {
                    if let Ok(code) = num_str.parse::<f64>() {
                        let g_int = code.round() as i32;
                        if (code - (g_int as f64)).abs() < 1e-6 {
                            match g_int {
                                0 => motion = MotionMode::Rapid,
                                1 => motion = MotionMode::Linear,
                                2 => motion = MotionMode::ArcCw,
                                3 => motion = MotionMode::ArcCcw,
                                28 | 53 => is_machine_home = true,
                                90 => incremental = false,
                                91 => incremental = true,
                                _ => {}
                            }
                        }
                    }
                }
                'M' => {
                    if let Ok(code) = num_str.parse::<i32>() {
                        match code {
                            3 | 4 => spindle_on = true,
                            5 => spindle_on = false,
                            2 | 30 => {
                                spindle_on = false;
                                has_program_end = true;
                            }
                            _ => {}
                        }
                    }
                }
                'T' => {
                    let tool_name = format!("T{num_str}");
                    if tools_seen.insert(tool_name.clone()) {
                        tools_used.push(tool_name);
                    }
                }
                'F' => {
                    if let Ok(f_val) = num_str.parse::<f64>() {
                        if f_val.is_finite() {
                            feed_mm_min = f_val;
                        }
                    }
                }
                'X' => {
                    if let Ok(v) = num_str.parse::<f64>() {
                        if v.is_finite() {
                            cmd_x = Some(v);
                        }
                    }
                }
                'Y' => {
                    if let Ok(v) = num_str.parse::<f64>() {
                        if v.is_finite() {
                            cmd_y = Some(v);
                        }
                    }
                }
                'Z' => {
                    if let Ok(v) = num_str.parse::<f64>() {
                        if v.is_finite() {
                            cmd_z = Some(v);
                        }
                    }
                }
                'I' | 'J' | 'K' | 'R' => {
                    if num_str.parse::<f64>().is_ok() {
                        has_arc_param = true;
                    }
                }
                _ => {}
            }
        }

        if is_machine_home {
            if let Some(z) = cmd_z {
                if !incremental {
                    z_pos = z;
                } else {
                    z_pos += z;
                }
                prev_z_known = true;
            }
            continue;
        }

        let has_move = cmd_x.is_some() || cmd_y.is_some() || cmd_z.is_some() || has_arc_param;
        if !has_move {
            continue;
        }

        let new_x = match cmd_x {
            Some(v) => {
                if incremental {
                    x_pos + v
                } else {
                    v
                }
            }
            None => x_pos,
        };
        let new_y = match cmd_y {
            Some(v) => {
                if incremental {
                    y_pos + v
                } else {
                    v
                }
            }
            None => y_pos,
        };
        let new_z = match cmd_z {
            Some(v) => {
                if incremental {
                    z_pos + v
                } else {
                    v
                }
            }
            None => z_pos,
        };

        let dx = new_x - x_pos;
        let dy = new_y - y_pos;
        let dz = new_z - z_pos;
        let dist = (dx * dx + dy * dy + dz * dz).sqrt();

        match motion {
            MotionMode::Rapid => {
                if cmd_z.is_some() && new_z < input.safe_z_mm && (!prev_z_known || new_z < z_pos) {
                    errors.push(Diagnostic {
                        line: line_no,
                        code: "RAPID_PLUNGE",
                        message: format!(
                            "Rapid move G00 plunges Z={new_z:.3} mm below safe_z_mm={:.3} mm",
                            input.safe_z_mm
                        ),
                    });
                }
            }
            MotionMode::Linear | MotionMode::ArcCw | MotionMode::ArcCcw => {
                if !spindle_on {
                    errors.push(Diagnostic {
                        line: line_no,
                        code: "SPINDLE_OFF_CUT",
                        message: "Cutting move commanded while spindle is off (missing M03/M04)".to_string(),
                    });
                }
                if feed_mm_min <= 0.0 {
                    errors.push(Diagnostic {
                        line: line_no,
                        code: "MISSING_FEEDRATE",
                        message: "Cutting move commanded without active positive feedrate F > 0".to_string(),
                    });
                } else if dist > 0.0 {
                    cutting_time_sec += dist / (feed_mm_min / 60.0);
                }
            }
            MotionMode::None => {}
        }

        if cmd_x.is_some() {
            x_track.record(new_x);
        }
        if cmd_y.is_some() {
            y_track.record(new_y);
        }
        if cmd_z.is_some() {
            z_track.record(new_z);
            prev_z_known = true;
        }

        x_pos = new_x;
        y_pos = new_y;
        z_pos = new_z;
    }

    if !has_program_end {
        warnings.push(Diagnostic {
            line: line_count,
            code: "MISSING_PROGRAM_END",
            message: "Program does not contain M30 or M02 end-of-program code".to_string(),
        });
    }

    let (x_min, x_max) = x_track.bounds();
    let (y_min, y_max) = y_track.bounds();
    let (z_min, z_max) = z_track.bounds();

    serde_json::to_string(&OkOut {
        ok: true,
        valid: errors.is_empty(),
        line_count,
        tools_used,
        bounding_box_mm: BoundingBox {
            x_min,
            x_max,
            y_min,
            y_max,
            z_min,
            z_max,
        },
        estimated_cutting_time_sec: round2(cutting_time_sec),
        errors,
        warnings,
    })
    .unwrap_or_else(|e| encode_err(&format!("serialize error: {e}")))
}

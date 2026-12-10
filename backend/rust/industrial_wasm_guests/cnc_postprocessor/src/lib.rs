use serde::{Deserialize, Serialize};
use std::collections::BTreeSet;

#[derive(Deserialize)]
struct Point2D {
    x: f64,
    y: f64,
    #[serde(default)]
    z: Option<f64>,
}

#[derive(Deserialize)]
struct Operation {
    kind: String,
    tool_number: u32,
    spindle_rpm: f64,
    feed_mm_min: f64,
    #[serde(default)]
    plunge_feed_mm_min: Option<f64>,
    #[serde(default)]
    depth_mm: f64,
    #[serde(default)]
    peck_mm: Option<f64>,
    #[serde(default)]
    retract_mm: Option<f64>,
    #[serde(default)]
    stepdown_mm: Option<f64>,
    #[serde(default)]
    holes: Vec<Point2D>,
    #[serde(default)]
    points: Vec<Point2D>,
    #[serde(default)]
    x0: f64,
    #[serde(default)]
    y0: f64,
    #[serde(default)]
    x1: f64,
    #[serde(default)]
    y1: f64,
    #[serde(default)]
    stepover_mm: Option<f64>,
}

fn default_program_name() -> String {
    "0001".to_string()
}

fn default_work_offset() -> String {
    "G54".to_string()
}

fn default_safe_z() -> f64 {
    25.0
}

fn default_coolant() -> bool {
    true
}

#[derive(Deserialize)]
struct Input {
    controller: String,
    #[serde(default = "default_program_name")]
    program_name: String,
    #[serde(default)]
    part_name: Option<String>,
    #[serde(default = "default_work_offset")]
    work_offset: String,
    #[serde(default = "default_safe_z")]
    safe_z_mm: f64,
    #[serde(default = "default_coolant")]
    coolant: bool,
    operations: Vec<Operation>,
}

#[derive(Serialize)]
struct OkOut {
    ok: bool,
    controller: String,
    program_name: String,
    gcode: String,
    line_count: usize,
    tools_used: Vec<String>,
    cutting_distance_mm: f64,
    rapid_distance_mm: f64,
    estimated_cycle_time_min: f64,
    warnings: Vec<String>,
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

fn fmt_coord(v: f64) -> String {
    let r = round3(v);
    if (r - r.round()).abs() < 1e-6 {
        format!("{:.1}", r)
    } else {
        let s = format!("{:.3}", r);
        s.trim_end_matches('0').to_string()
    }
}

fn sanitize_ident(raw: &str, fallback: &str) -> String {
    let cleaned: String = raw
        .chars()
        .filter(|c| c.is_ascii_alphanumeric() || *c == '_')
        .take(24)
        .collect();
    if cleaned.is_empty() {
        fallback.to_string()
    } else {
        cleaned.to_ascii_uppercase()
    }
}

fn fanuc_program_number(raw: &str) -> String {
    let digits: String = raw.chars().filter(|c| c.is_ascii_digit()).take(4).collect();
    if digits.is_empty() {
        "0001".to_string()
    } else {
        format!("{:0>4}", digits)
    }
}

fn dist3(ax: f64, ay: f64, az: f64, bx: f64, by: f64, bz: f64) -> f64 {
    let dx = bx - ax;
    let dy = by - ay;
    let dz = bz - az;
    (dx * dx + dy * dy + dz * dz).sqrt()
}

struct Metrics {
    cur_x: f64,
    cur_y: f64,
    cur_z: f64,
    cutting_mm: f64,
    rapid_mm: f64,
    cut_time_min: f64,
}

impl Metrics {
    fn new(safe_z: f64) -> Self {
        Self {
            cur_x: 0.0,
            cur_y: 0.0,
            cur_z: safe_z,
            cutting_mm: 0.0,
            rapid_mm: 0.0,
            cut_time_min: 0.0,
        }
    }

    fn rapid_to(&mut self, x: f64, y: f64, z: f64) {
        let d = dist3(self.cur_x, self.cur_y, self.cur_z, x, y, z);
        self.rapid_mm += d;
        self.cur_x = x;
        self.cur_y = y;
        self.cur_z = z;
    }

    fn cut_to(&mut self, x: f64, y: f64, z: f64, feed: f64) {
        let d = dist3(self.cur_x, self.cur_y, self.cur_z, x, y, z);
        self.cutting_mm += d;
        if feed > 0.0 {
            self.cut_time_min += d / feed;
        }
        self.cur_x = x;
        self.cur_y = y;
        self.cur_z = z;
    }
}

fn facing_passes(op: &Operation) -> Result<Vec<(f64, f64)>, String> {
    let x_min = op.x0.min(op.x1);
    let x_max = op.x0.max(op.x1);
    let y_min = op.y0.min(op.y1);
    let y_max = op.y0.max(op.y1);
    if (x_max - x_min).abs() < 1e-6 || (y_max - y_min).abs() < 1e-6 {
        return Err("facing operation requires non-zero x0..x1 and y0..y1 area".to_string());
    }
    let stepover = op.stepover_mm.unwrap_or(10.0);
    if !stepover.is_finite() || stepover <= 0.0 {
        return Err("facing stepover_mm must be > 0".to_string());
    }
    let mut pts = Vec::new();
    let mut y = y_min;
    let mut forward = true;
    let mut guard = 0usize;
    while y <= y_max + 1e-6 && guard < 2000 {
        let clamped_y = y.min(y_max);
        if forward {
            pts.push((x_min, clamped_y));
            pts.push((x_max, clamped_y));
        } else {
            pts.push((x_max, clamped_y));
            pts.push((x_min, clamped_y));
        }
        if (clamped_y - y_max).abs() < 1e-6 {
            break;
        }
        y += stepover;
        forward = !forward;
        guard += 1;
    }
    Ok(pts)
}

fn handle_json(raw: &str) -> String {
    let input: Input = match serde_json::from_str(raw) {
        Ok(v) => v,
        Err(e) => return encode_err(&format!("invalid input JSON: {e}")),
    };

    let controller = input.controller.trim().to_ascii_lowercase();
    if !matches!(
        controller.as_str(),
        "fanuc" | "siemens_840d" | "heidenhain_tnc" | "baltsystem_nc210"
    ) {
        return encode_err(
            "controller must be one of: fanuc, siemens_840d, heidenhain_tnc, baltsystem_nc210",
        );
    }

    if !input.safe_z_mm.is_finite() || input.safe_z_mm <= 0.0 {
        return encode_err("safe_z_mm must be > 0");
    }
    if input.operations.is_empty() {
        return encode_err("operations must be a non-empty array");
    }

    let safe_z = input.safe_z_mm;
    let work_offset = {
        let w = input.work_offset.trim().to_ascii_uppercase();
        if w.is_empty() {
            "G54".to_string()
        } else {
            w
        }
    };
    let prog_ident = sanitize_ident(&input.program_name, "0001");
    let part_comment = input
        .part_name
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .unwrap_or("AI_DOCS_PART");

    let mut lines: Vec<String> = Vec::new();
    let mut warnings: Vec<String> = Vec::new();
    let mut tools_used: BTreeSet<String> = BTreeSet::new();
    let mut metrics = Metrics::new(safe_z);

    // Program header
    match controller.as_str() {
        "fanuc" => {
            let num = fanuc_program_number(&input.program_name);
            lines.push("%".to_string());
            lines.push(format!("O{num} ({part_comment})"));
            lines.push(format!("G90 G17 G21 G40 G49 G80 {work_offset}"));
            lines.push(format!("G00 Z{}", fmt_coord(safe_z)));
        }
        "siemens_840d" => {
            lines.push(format!(";%_N_{prog_ident}_MPF"));
            lines.push(format!("; PART: {part_comment}"));
            lines.push(format!("G90 G17 G710 {work_offset}"));
            lines.push(format!("G0 Z{}", fmt_coord(safe_z)));
        }
        "heidenhain_tnc" => {
            lines.push(format!("0 BEGIN PGM {prog_ident} MM"));
            lines.push(format!("1 ; PART: {part_comment}"));
            lines.push("2 BLK FORM 0.1 Z X+0 Y+0 Z-50".to_string());
            lines.push("3 BLK FORM 0.2 X+200 Y+200 Z+0".to_string());
        }
        "baltsystem_nc210" => {
            lines.push(format!("(DIS,\"{part_comment}\")"));
            lines.push("(UAO,1)".to_string());
            lines.push("G90 G17 G71".to_string());
            lines.push(format!("G00 Z{}", fmt_coord(safe_z)));
        }
        _ => unreachable!(),
    }

    let mut heidenhain_block: usize = 4;
    let mut push_hh = |lines: &mut Vec<String>, text: String| {
        lines.push(format!("{heidenhain_block} {text}"));
        heidenhain_block += 1;
    };

    for (idx, op) in input.operations.iter().enumerate() {
        if op.tool_number == 0 || op.tool_number > 99 {
            return encode_err(&format!(
                "operation[{idx}].tool_number must be between 1 and 99"
            ));
        }
        if !op.spindle_rpm.is_finite() || op.spindle_rpm <= 0.0 {
            return encode_err(&format!("operation[{idx}].spindle_rpm must be > 0"));
        }
        if !op.feed_mm_min.is_finite() || op.feed_mm_min <= 0.0 {
            return encode_err(&format!("operation[{idx}].feed_mm_min must be > 0"));
        }
        let kind = op.kind.trim().to_ascii_lowercase();
        let plunge_feed = op
            .plunge_feed_mm_min
            .filter(|f| f.is_finite() && *f > 0.0)
            .unwrap_or((op.feed_mm_min * 0.4).max(30.0));
        let rpm = op.spindle_rpm.round() as u32;
        let feed = round2(op.feed_mm_min);
        let pfeed = round2(plunge_feed);
        let tnum = op.tool_number;
        tools_used.insert(format!("T{tnum:02}"));

        // Tool change & spindle start
        match controller.as_str() {
            "fanuc" => {
                lines.push(format!("(OP {} - {})", idx + 1, kind.to_ascii_uppercase()));
                lines.push(format!("T{tnum:02} M06"));
                lines.push(format!("G43 H{tnum:02} Z{}", fmt_coord(safe_z)));
                lines.push(format!("M03 S{rpm}"));
                if input.coolant {
                    lines.push("M08".to_string());
                }
            }
            "siemens_840d" => {
                lines.push(format!("; OP {} - {}", idx + 1, kind.to_ascii_uppercase()));
                lines.push(format!("T=\"T{tnum:02}\""));
                lines.push("M6".to_string());
                lines.push("D1".to_string());
                lines.push(format!("S{rpm} M3"));
                if input.coolant {
                    lines.push("M8".to_string());
                }
                lines.push(format!("G0 Z{}", fmt_coord(safe_z)));
            }
            "heidenhain_tnc" => {
                push_hh(&mut lines, format!("; OP {} - {}", idx + 1, kind.to_ascii_uppercase()));
                push_hh(&mut lines, format!("TOOL CALL {tnum} Z S{rpm}"));
                push_hh(
                    &mut lines,
                    format!(
                        "L Z+{} R0 FMAX {}",
                        fmt_coord(safe_z),
                        if input.coolant { "M3 M8" } else { "M3" }
                    ),
                );
            }
            "baltsystem_nc210" => {
                lines.push(format!("(DIS,\"OP {} {}\")", idx + 1, kind.to_ascii_uppercase()));
                lines.push(format!("T{tnum}.{tnum} M6"));
                lines.push(format!("M03 S{rpm}"));
                if input.coolant {
                    lines.push("M08".to_string());
                }
                lines.push(format!("G00 Z{}", fmt_coord(safe_z)));
            }
            _ => unreachable!(),
        }

        match kind.as_str() {
            "drilling" => {
                if op.holes.is_empty() {
                    return encode_err(&format!(
                        "operation[{idx}] drilling requires non-empty holes array"
                    ));
                }
                if !op.depth_mm.is_finite() || op.depth_mm <= 0.0 {
                    return encode_err(&format!(
                        "operation[{idx}] drilling requires depth_mm > 0"
                    ));
                }
                let depth = op.depth_mm;
                let retract = op
                    .retract_mm
                    .filter(|r| r.is_finite() && *r > 0.0)
                    .unwrap_or(2.0);
                let peck = op.peck_mm.filter(|q| q.is_finite() && *q > 0.0);

                if controller == "heidenhain_tnc" {
                    let q202 = peck.unwrap_or(depth);
                    push_hh(&mut lines, "CYCL DEF 200 DRILLING ~".to_string());
                    push_hh(&mut lines, format!("  Q200=+{} ; SET-UP CLEARANCE ~", fmt_coord(retract)));
                    push_hh(&mut lines, format!("  Q201=-{} ; DEPTH ~", fmt_coord(depth)));
                    push_hh(&mut lines, format!("  Q206={} ; FEED RATE FOR PLUNGING ~", fmt_coord(pfeed)));
                    push_hh(&mut lines, format!("  Q202=+{} ; PLUNGING DEPTH ~", fmt_coord(q202)));
                    push_hh(&mut lines, format!("  Q204=+{} ; 2ND SET-UP CLEARANCE", fmt_coord(safe_z)));
                }

                for (h_idx, hole) in op.holes.iter().enumerate() {
                    metrics.rapid_to(hole.x, hole.y, safe_z);
                    metrics.rapid_to(hole.x, hole.y, retract);
                    let peck_count = match peck {
                        Some(q) => (depth / q).ceil().max(1.0),
                        None => 1.0,
                    };
                    metrics.cut_to(hole.x, hole.y, -depth, pfeed);
                    if peck_count > 1.0 {
                        metrics.rapid_mm += depth * (peck_count - 1.0) * 0.5;
                    }
                    metrics.rapid_to(hole.x, hole.y, retract);

                    match controller.as_str() {
                        "fanuc" => {
                            if h_idx == 0 {
                                lines.push(format!(
                                    "G00 X{} Y{} Z{}",
                                    fmt_coord(hole.x),
                                    fmt_coord(hole.y),
                                    fmt_coord(safe_z)
                                ));
                                lines.push(format!(
                                    "G01 Z{} F{}",
                                    fmt_coord(retract),
                                    fmt_coord(pfeed)
                                ));
                                if let Some(q) = peck {
                                    lines.push(format!(
                                        "G98 G83 X{} Y{} Z-{} R{} Q{} F{}",
                                        fmt_coord(hole.x),
                                        fmt_coord(hole.y),
                                        fmt_coord(depth),
                                        fmt_coord(retract),
                                        fmt_coord(q),
                                        fmt_coord(pfeed)
                                    ));
                                } else {
                                    lines.push(format!(
                                        "G98 G81 X{} Y{} Z-{} R{} F{}",
                                        fmt_coord(hole.x),
                                        fmt_coord(hole.y),
                                        fmt_coord(depth),
                                        fmt_coord(retract),
                                        fmt_coord(pfeed)
                                    ));
                                }
                            } else {
                                lines.push(format!(
                                    "X{} Y{}",
                                    fmt_coord(hole.x),
                                    fmt_coord(hole.y)
                                ));
                            }
                        }
                        "siemens_840d" => {
                            lines.push(format!(
                                "G0 X{} Y{} Z{}",
                                fmt_coord(hole.x),
                                fmt_coord(hole.y),
                                fmt_coord(safe_z)
                            ));
                            lines.push(format!("F{}", fmt_coord(pfeed)));
                            if let Some(q) = peck {
                                lines.push(format!(
                                    "CYCLE83({},0,{},-{},,{},,,1,0,1,0)",
                                    fmt_coord(safe_z),
                                    fmt_coord(retract),
                                    fmt_coord(depth),
                                    fmt_coord(q)
                                ));
                            } else {
                                lines.push(format!(
                                    "CYCLE81({},0,{},-{},)",
                                    fmt_coord(safe_z),
                                    fmt_coord(retract),
                                    fmt_coord(depth)
                                ));
                            }
                        }
                        "heidenhain_tnc" => {
                            push_hh(
                                &mut lines,
                                format!(
                                    "L X{} Y{} R0 FMAX M99",
                                    fmt_coord(hole.x),
                                    fmt_coord(hole.y)
                                ),
                            );
                        }
                        "baltsystem_nc210" => {
                            lines.push(format!(
                                "G00 X{} Y{} Z{}",
                                fmt_coord(hole.x),
                                fmt_coord(hole.y),
                                fmt_coord(safe_z)
                            ));
                            lines.push(format!(
                                "G01 Z{} F{}",
                                fmt_coord(retract),
                                fmt_coord(pfeed)
                            ));
                            lines.push(format!(
                                "G01 Z-{} F{}",
                                fmt_coord(depth),
                                fmt_coord(pfeed)
                            ));
                            lines.push(format!("G00 Z{}", fmt_coord(safe_z)));
                        }
                        _ => unreachable!(),
                    }
                }

                if controller == "fanuc" {
                    lines.push("G80".to_string());
                    lines.push(format!("G00 Z{}", fmt_coord(safe_z)));
                } else if controller == "siemens_840d" {
                    lines.push(format!("G0 Z{}", fmt_coord(safe_z)));
                } else if controller == "heidenhain_tnc" {
                    push_hh(&mut lines, format!("L Z+{} R0 FMAX", fmt_coord(safe_z)));
                }
                metrics.rapid_to(metrics.cur_x, metrics.cur_y, safe_z);
            }
            "contour" | "facing" => {
                let path_pts: Vec<(f64, f64, Option<f64>)> = if kind == "facing" {
                    match facing_passes(op) {
                        Ok(pts) => pts.into_iter().map(|(x, y)| (x, y, None)).collect(),
                        Err(msg) => return encode_err(&format!("operation[{idx}] {msg}")),
                    }
                } else {
                    if op.points.len() < 2 {
                        return encode_err(&format!(
                            "operation[{idx}] contour requires at least 2 points"
                        ));
                    }
                    op.points.iter().map(|p| (p.x, p.y, p.z)).collect()
                };

                let total_depth = if op.depth_mm > 0.0 { op.depth_mm } else { 1.0 };
                let stepdown = op
                    .stepdown_mm
                    .filter(|s| s.is_finite() && *s > 0.0)
                    .unwrap_or(total_depth);
                let num_passes = ((total_depth / stepdown).ceil() as usize).clamp(1, 200);
                if num_passes == 200 {
                    warnings.push(format!(
                        "operation[{idx}] stepdown pass count clamped to 200"
                    ));
                }

                for pass in 1..=num_passes {
                    let z_level = -(stepdown * pass as f64).min(total_depth);
                    let (sx, sy, sz) = path_pts[0];
                    let start_z = sz.unwrap_or(z_level);
                    let approach_z = 2.0_f64.min(safe_z);

                    metrics.rapid_to(sx, sy, safe_z);
                    metrics.cut_to(sx, sy, approach_z, pfeed);
                    metrics.cut_to(sx, sy, start_z, pfeed);

                    match controller.as_str() {
                        "fanuc" | "baltsystem_nc210" => {
                            lines.push(format!(
                                "G00 X{} Y{} Z{}",
                                fmt_coord(sx),
                                fmt_coord(sy),
                                fmt_coord(safe_z)
                            ));
                            lines.push(format!(
                                "G01 Z{} F{}",
                                fmt_coord(start_z),
                                fmt_coord(pfeed)
                            ));
                        }
                        "siemens_840d" => {
                            lines.push(format!(
                                "G0 X{} Y{} Z{}",
                                fmt_coord(sx),
                                fmt_coord(sy),
                                fmt_coord(safe_z)
                            ));
                            lines.push(format!(
                                "G1 Z{} F{}",
                                fmt_coord(start_z),
                                fmt_coord(pfeed)
                            ));
                        }
                        "heidenhain_tnc" => {
                            push_hh(
                                &mut lines,
                                format!("L X{} Y{} R0 FMAX", fmt_coord(sx), fmt_coord(sy)),
                            );
                            push_hh(
                                &mut lines,
                                format!("L Z{} R0 F{}", fmt_coord(start_z), fmt_coord(pfeed)),
                            );
                        }
                        _ => unreachable!(),
                    }

                    for &(px, py, pz) in &path_pts[1..] {
                        let target_z = pz.unwrap_or(z_level);
                        metrics.cut_to(px, py, target_z, feed);
                        match controller.as_str() {
                            "fanuc" | "baltsystem_nc210" => {
                                if pz.is_some() {
                                    lines.push(format!(
                                        "G01 X{} Y{} Z{} F{}",
                                        fmt_coord(px),
                                        fmt_coord(py),
                                        fmt_coord(target_z),
                                        fmt_coord(feed)
                                    ));
                                } else {
                                    lines.push(format!(
                                        "G01 X{} Y{} F{}",
                                        fmt_coord(px),
                                        fmt_coord(py),
                                        fmt_coord(feed)
                                    ));
                                }
                            }
                            "siemens_840d" => {
                                if pz.is_some() {
                                    lines.push(format!(
                                        "G1 X{} Y{} Z{} F{}",
                                        fmt_coord(px),
                                        fmt_coord(py),
                                        fmt_coord(target_z),
                                        fmt_coord(feed)
                                    ));
                                } else {
                                    lines.push(format!(
                                        "G1 X{} Y{} F{}",
                                        fmt_coord(px),
                                        fmt_coord(py),
                                        fmt_coord(feed)
                                    ));
                                }
                            }
                            "heidenhain_tnc" => {
                                if pz.is_some() {
                                    push_hh(
                                        &mut lines,
                                        format!(
                                            "L X{} Y{} Z{} R0 F{}",
                                            fmt_coord(px),
                                            fmt_coord(py),
                                            fmt_coord(target_z),
                                            fmt_coord(feed)
                                        ),
                                    );
                                } else {
                                    push_hh(
                                        &mut lines,
                                        format!(
                                            "L X{} Y{} R0 F{}",
                                            fmt_coord(px),
                                            fmt_coord(py),
                                            fmt_coord(feed)
                                        ),
                                    );
                                }
                            }
                            _ => unreachable!(),
                        }
                    }

                    metrics.rapid_to(metrics.cur_x, metrics.cur_y, safe_z);
                    match controller.as_str() {
                        "fanuc" | "baltsystem_nc210" => {
                            lines.push(format!("G00 Z{}", fmt_coord(safe_z)));
                        }
                        "siemens_840d" => {
                            lines.push(format!("G0 Z{}", fmt_coord(safe_z)));
                        }
                        "heidenhain_tnc" => {
                            push_hh(&mut lines, format!("L Z+{} R0 FMAX", fmt_coord(safe_z)));
                        }
                        _ => unreachable!(),
                    }
                }
            }
            _ => {
                return encode_err(&format!(
                    "operation[{idx}].kind must be one of: drilling, contour, facing"
                ));
            }
        }
    }

    // Program footer
    match controller.as_str() {
        "fanuc" => {
            if input.coolant {
                lines.push("M09".to_string());
            }
            lines.push("M05".to_string());
            lines.push("M30".to_string());
            lines.push("%".to_string());
        }
        "siemens_840d" => {
            if input.coolant {
                lines.push("M9".to_string());
            }
            lines.push("M5".to_string());
            lines.push("M30".to_string());
        }
        "heidenhain_tnc" => {
            push_hh(
                &mut lines,
                format!(
                    "L Z+{} R0 FMAX {}",
                    fmt_coord(safe_z),
                    if input.coolant { "M9 M5 M30" } else { "M5 M30" }
                ),
            );
            push_hh(&mut lines, format!("END PGM {prog_ident} MM"));
        }
        "baltsystem_nc210" => {
            if input.coolant {
                lines.push("M09".to_string());
            }
            lines.push("M05".to_string());
            lines.push("M30".to_string());
        }
        _ => unreachable!(),
    }

    let rapid_time_min = metrics.rapid_mm / 15000.0;
    let tool_change_min = (tools_used.len() as f64) * 0.15;
    let total_min = metrics.cut_time_min + rapid_time_min + tool_change_min;

    let line_count = lines.len();
    let gcode = lines.join("\n") + "\n";

    serde_json::to_string(&OkOut {
        ok: true,
        controller,
        program_name: prog_ident,
        gcode,
        line_count,
        tools_used: tools_used.into_iter().collect(),
        cutting_distance_mm: round2(metrics.cutting_mm),
        rapid_distance_mm: round2(metrics.rapid_mm),
        estimated_cycle_time_min: round3(total_min),
        warnings,
    })
    .unwrap_or_else(|_| encode_err("serialization_failed"))
}

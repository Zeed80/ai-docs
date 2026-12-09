use serde::{Deserialize, Serialize};

#[derive(Deserialize)]
struct Input {
    nominal_mm: f64,
    #[serde(default)]
    hole_zone: Option<String>,
    #[serde(default)]
    shaft_zone: Option<String>,
}

#[derive(Serialize)]
struct HoleResult {
    zone: String,
    #[serde(rename = "ES_um")]
    es_um: f64,
    #[serde(rename = "EI_um")]
    ei_um: f64,
    max_mm: f64,
    min_mm: f64,
    tolerance_um: f64,
}

#[derive(Serialize)]
struct ShaftResult {
    zone: String,
    es_um: f64,
    ei_um: f64,
    max_mm: f64,
    min_mm: f64,
    tolerance_um: f64,
}

#[derive(Serialize)]
struct FitResult {
    #[serde(rename = "type")]
    fit_type: &'static str,
    type_ru: &'static str,
    min_clearance_um: f64,
    max_clearance_um: f64,
}

#[derive(Serialize)]
struct OkOut {
    ok: bool,
    nominal_mm: f64,
    tolerance_unit_i_um: f64,
    #[serde(skip_serializing_if = "Option::is_none")]
    hole: Option<HoleResult>,
    #[serde(skip_serializing_if = "Option::is_none")]
    shaft: Option<ShaftResult>,
    #[serde(skip_serializing_if = "Option::is_none")]
    fit: Option<FitResult>,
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

fn round6(v: f64) -> f64 {
    (v * 1_000_000.0).round() / 1_000_000.0
}

fn round3(v: f64) -> f64 {
    (v * 1_000.0).round() / 1_000.0
}

// 13 ISO 286-1 / GOST 25346 diameter steps from 1 mm to 500 mm.
const SIZE_STEPS: [(f64, f64); 13] = [
    (1.0, 3.0),
    (3.0, 6.0),
    (6.0, 10.0),
    (10.0, 18.0),
    (18.0, 30.0),
    (30.0, 50.0),
    (50.0, 80.0),
    (80.0, 120.0),
    (120.0, 180.0),
    (180.0, 250.0),
    (250.0, 315.0),
    (315.0, 400.0),
    (400.0, 500.0),
];

// IT4..IT14 standard tolerance widths in micrometres (IT4 is retained for Delta = IT_n - IT_{n-1} on IT5).
const IT_TABLE_UM: [[i32; 13]; 11] = [
    // IT4
    [3, 4, 4, 5, 6, 7, 8, 10, 12, 14, 15, 16, 18],
    // IT5
    [4, 5, 6, 8, 9, 11, 13, 15, 18, 20, 23, 25, 27],
    // IT6
    [6, 8, 9, 11, 13, 16, 19, 22, 25, 29, 32, 36, 40],
    // IT7
    [10, 12, 15, 18, 21, 25, 30, 35, 40, 46, 52, 57, 63],
    // IT8
    [14, 18, 22, 27, 33, 39, 46, 54, 63, 72, 81, 89, 97],
    // IT9
    [25, 30, 36, 43, 52, 62, 74, 87, 100, 115, 130, 140, 155],
    // IT10
    [40, 48, 58, 70, 84, 100, 120, 140, 160, 185, 210, 230, 250],
    // IT11
    [60, 75, 90, 110, 130, 160, 190, 220, 250, 290, 320, 360, 400],
    // IT12
    [100, 120, 150, 180, 210, 250, 300, 350, 400, 460, 520, 570, 630],
    // IT13
    [140, 180, 220, 270, 330, 390, 460, 540, 630, 720, 810, 890, 970],
    // IT14
    [250, 300, 360, 430, 520, 620, 740, 870, 1000, 1150, 1300, 1400, 1550],
];

// Shaft upper deviations es (um) for d, e, f, g
const SHAFT_D_ES: [i32; 13] = [-20, -30, -40, -50, -65, -80, -100, -120, -145, -170, -190, -210, -230];
const SHAFT_E_ES: [i32; 13] = [-14, -20, -25, -32, -40, -50, -60, -72, -85, -100, -110, -125, -135];
const SHAFT_F_ES: [i32; 13] = [-6, -10, -13, -16, -20, -25, -30, -36, -43, -50, -56, -62, -68];
const SHAFT_G_ES: [i32; 13] = [-2, -4, -5, -6, -7, -9, -10, -12, -14, -15, -17, -18, -20];

// Shaft lower deviations ei (um) for k (IT<=7), m, n, p
const SHAFT_K_EI: [i32; 13] = [0, 1, 1, 1, 2, 2, 2, 3, 3, 4, 4, 4, 5];
const SHAFT_M_EI: [i32; 13] = [2, 4, 6, 7, 8, 9, 11, 13, 15, 17, 20, 21, 23];
const SHAFT_N_EI: [i32; 13] = [4, 8, 10, 12, 15, 17, 20, 23, 27, 31, 34, 37, 40];
const SHAFT_P_EI: [i32; 13] = [6, 12, 15, 18, 22, 26, 32, 37, 43, 50, 56, 62, 68];

// Sub-steps for shaft r and s fundamental deviations (ISO 286-2)
const RS_SUB_STEPS: &[(f64, i32, i32)] = &[
    (3.0, 10, 14),
    (6.0, 15, 19),
    (10.0, 19, 23),
    (18.0, 23, 28),
    (30.0, 28, 35),
    (50.0, 34, 43),
    (65.0, 41, 53),
    (80.0, 43, 59),
    (100.0, 51, 71),
    (120.0, 54, 79),
    (140.0, 63, 92),
    (160.0, 65, 100),
    (180.0, 68, 108),
    (200.0, 77, 122),
    (225.0, 80, 130),
    (250.0, 84, 140),
    (280.0, 94, 158),
    (315.0, 98, 170),
    (355.0, 108, 190),
    (400.0, 114, 208),
    (450.0, 126, 232),
    (500.0, 132, 252),
];

fn step_index(nominal_mm: f64) -> Option<usize> {
    if !nominal_mm.is_finite() || nominal_mm < 1.0 || nominal_mm > 500.0 {
        return None;
    }
    if nominal_mm <= 3.0 {
        return Some(0);
    }
    for (idx, &(_lo, hi)) in SIZE_STEPS.iter().enumerate().skip(1) {
        if nominal_mm <= hi {
            return Some(idx);
        }
    }
    None
}

fn rs_deviations(nominal_mm: f64) -> (i32, i32) {
    for &(hi, r_ei, s_ei) in RS_SUB_STEPS {
        if nominal_mm <= hi {
            return (r_ei, s_ei);
        }
    }
    (132, 252)
}

fn it_um(grade: u8, idx: usize) -> Option<i32> {
    if !(5..=14).contains(&grade) {
        return None;
    }
    Some(IT_TABLE_UM[(grade - 4) as usize][idx])
}

fn delta_um(grade: u8, idx: usize) -> i32 {
    // Delta = IT_n - IT_{n-1}
    let cur = IT_TABLE_UM[(grade - 4) as usize][idx];
    let prev = IT_TABLE_UM[(grade - 5) as usize][idx];
    cur - prev
}

fn parse_zone(zone: &str) -> Result<(&str, u8), String> {
    let trimmed = zone.trim();
    if trimmed.is_empty() {
        return Err("empty tolerance zone".to_string());
    }
    let split_idx = trimmed
        .find(|c: char| c.is_ascii_digit())
        .ok_or_else(|| format!("missing IT grade digits in zone '{trimmed}'"))?;
    let (letter, digits) = trimmed.split_at(split_idx);
    if letter.is_empty() || !letter.chars().all(|c| c.is_ascii_alphabetic()) {
        return Err(format!("invalid fundamental deviation letter in '{trimmed}'"));
    }
    let grade: u8 = digits
        .parse()
        .map_err(|_| format!("invalid IT grade in '{trimmed}'"))?;
    if !(5..=14).contains(&grade) {
        return Err(format!(
            "unsupported IT grade IT{grade} in '{trimmed}' (supported: IT5..IT14)"
        ));
    }
    Ok((letter, grade))
}

fn compute_hole(nominal_mm: f64, idx: usize, zone: &str) -> Result<HoleResult, String> {
    let (letter, grade) = parse_zone(zone)?;
    let it = it_um(grade, idx).ok_or_else(|| "unsupported IT grade".to_string())? as f64;
    let delta = delta_um(grade, idx) as f64;

    let (es_um, ei_um) = match letter {
        "H" => (it, 0.0),
        "JS" => (it / 2.0, -it / 2.0),
        "E" => {
            let ei = (-SHAFT_E_ES[idx]) as f64;
            (ei + it, ei)
        }
        "F" => {
            let ei = (-SHAFT_F_ES[idx]) as f64;
            (ei + it, ei)
        }
        "G" => {
            let ei = (-SHAFT_G_ES[idx]) as f64;
            (ei + it, ei)
        }
        "K" => {
            let es = if grade <= 8 {
                if idx == 0 {
                    0.0
                } else {
                    (-SHAFT_K_EI[idx]) as f64 + delta
                }
            } else {
                0.0
            };
            (es, es - it)
        }
        "M" => {
            let es = if grade <= 8 {
                (-SHAFT_M_EI[idx]) as f64 + delta
            } else {
                (-SHAFT_M_EI[idx]) as f64
            };
            (es, es - it)
        }
        "N" => {
            let es = if grade <= 8 {
                (-SHAFT_N_EI[idx]) as f64 + delta
            } else {
                (-SHAFT_N_EI[idx]) as f64
            };
            (es, es - it)
        }
        "P" => {
            let es = if grade <= 7 {
                (-SHAFT_P_EI[idx]) as f64 + delta
            } else {
                (-SHAFT_P_EI[idx]) as f64
            };
            (es, es - it)
        }
        _ => {
            return Err(format!(
                "unsupported hole zone '{zone}' (supported holes: H, JS, K, M, N, P, F, G, E)"
            ));
        }
    };

    Ok(HoleResult {
        zone: zone.trim().to_string(),
        es_um: round3(es_um),
        ei_um: round3(ei_um),
        max_mm: round6(nominal_mm + es_um / 1000.0),
        min_mm: round6(nominal_mm + ei_um / 1000.0),
        tolerance_um: round3(it),
    })
}

fn compute_shaft(nominal_mm: f64, idx: usize, zone: &str) -> Result<ShaftResult, String> {
    let (letter, grade) = parse_zone(zone)?;
    let it = it_um(grade, idx).ok_or_else(|| "unsupported IT grade".to_string())? as f64;

    let (es_um, ei_um) = match letter {
        "h" => (0.0, -it),
        "g" => {
            let es = SHAFT_G_ES[idx] as f64;
            (es, es - it)
        }
        "f" => {
            let es = SHAFT_F_ES[idx] as f64;
            (es, es - it)
        }
        "e" => {
            let es = SHAFT_E_ES[idx] as f64;
            (es, es - it)
        }
        "d" => {
            let es = SHAFT_D_ES[idx] as f64;
            (es, es - it)
        }
        "js" => (it / 2.0, -it / 2.0),
        "k" => {
            let ei = if grade <= 7 {
                SHAFT_K_EI[idx] as f64
            } else {
                0.0
            };
            (ei + it, ei)
        }
        "m" => {
            let ei = SHAFT_M_EI[idx] as f64;
            (ei + it, ei)
        }
        "n" => {
            let ei = SHAFT_N_EI[idx] as f64;
            (ei + it, ei)
        }
        "p" => {
            let ei = SHAFT_P_EI[idx] as f64;
            (ei + it, ei)
        }
        "r" => {
            let (r_ei, _) = rs_deviations(nominal_mm);
            let ei = r_ei as f64;
            (ei + it, ei)
        }
        "s" => {
            let (_, s_ei) = rs_deviations(nominal_mm);
            let ei = s_ei as f64;
            (ei + it, ei)
        }
        _ => {
            return Err(format!(
                "unsupported shaft zone '{zone}' (supported shafts: h, g, f, e, d, js, k, m, n, p, r, s)"
            ));
        }
    };

    Ok(ShaftResult {
        zone: zone.trim().to_string(),
        es_um: round3(es_um),
        ei_um: round3(ei_um),
        max_mm: round6(nominal_mm + es_um / 1000.0),
        min_mm: round6(nominal_mm + ei_um / 1000.0),
        tolerance_um: round3(it),
    })
}

fn handle_json(raw: &str) -> String {
    let input: Input = match serde_json::from_str(raw) {
        Ok(v) => v,
        Err(e) => return encode_err(&format!("invalid input JSON: {e}")),
    };

    let idx = match step_index(input.nominal_mm) {
        Some(i) => i,
        None => {
            return encode_err("nominal_mm must be a finite number in range 1..500 mm");
        }
    };

    let hole_str = input
        .hole_zone
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty());
    let shaft_str = input
        .shaft_zone
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty());

    if hole_str.is_none() && shaft_str.is_none() {
        return encode_err("at least one of hole_zone or shaft_zone must be provided");
    }

    let hole = match hole_str {
        Some(z) => match compute_hole(input.nominal_mm, idx, z) {
            Ok(h) => Some(h),
            Err(e) => return encode_err(&e),
        },
        None => None,
    };

    let shaft = match shaft_str {
        Some(z) => match compute_shaft(input.nominal_mm, idx, z) {
            Ok(s) => Some(s),
            Err(e) => return encode_err(&e),
        },
        None => None,
    };

    let fit = match (&hole, &shaft) {
        (Some(h), Some(s)) => {
            let min_c = round3(h.ei_um - s.es_um);
            let max_c = round3(h.es_um - s.ei_um);
            let (fit_type, type_ru) = if min_c >= 0.0 {
                ("clearance", "с зазором")
            } else if max_c <= 0.0 {
                ("interference", "с натягом")
            } else {
                ("transition", "переходная")
            };
            Some(FitResult {
                fit_type,
                type_ru,
                min_clearance_um: min_c,
                max_clearance_um: max_c,
            })
        }
        _ => None,
    };

    let (d1, d2) = SIZE_STEPS[idx];
    let d_geom = (d1 * d2).sqrt();
    let tol_unit_i = round3(0.45 * d_geom.cbrt() + 0.001 * d_geom);

    serde_json::to_string(&OkOut {
        ok: true,
        nominal_mm: input.nominal_mm,
        tolerance_unit_i_um: tol_unit_i,
        hole,
        shaft,
        fit,
    })
    .unwrap_or_else(|e| encode_err(&format!("serialize error: {e}")))
}

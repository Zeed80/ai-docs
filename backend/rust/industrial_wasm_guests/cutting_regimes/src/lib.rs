use serde::{Deserialize, Serialize};
use std::f64::consts::PI;

#[derive(Deserialize)]
struct Input {
    operation: String,
    iso_group: String,
    tool_diameter_mm: f64,
    #[serde(default)]
    vc_m_min: Option<f64>,
    #[serde(default)]
    fz_mm: Option<f64>,
    #[serde(default)]
    fn_mm_rev: Option<f64>,
    #[serde(default)]
    teeth: Option<u32>,
    #[serde(default)]
    ap_mm: Option<f64>,
    #[serde(default)]
    ae_mm: Option<f64>,
    #[serde(default)]
    machine_max_rpm: Option<f64>,
    #[serde(default)]
    machine_power_kw: Option<f64>,
}

#[derive(Serialize)]
struct OkOut {
    ok: bool,
    operation: String,
    iso_group: String,
    spindle_rpm: u64,
    effective_vc_m_min: f64,
    feed_mm_rev: f64,
    feed_mm_min: f64,
    mrr_cm3_min: f64,
    cutting_power_kw: f64,
    spindle_torque_nm: f64,
    power_utilization_pct: f64,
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

fn round2(v: f64) -> f64 {
    (v * 100.0).round() / 100.0
}

fn round3(v: f64) -> f64 {
    (v * 1000.0).round() / 1000.0
}

struct IsoDefaults {
    kc1_1: f64,
    mc: f64,
    vc_milling: f64,
    vc_turning: f64,
    vc_drilling: f64,
    fz_milling: f64,
    fn_turning: f64,
    fn_drilling: f64,
}

fn iso_defaults(group: &str) -> Option<IsoDefaults> {
    match group {
        "P" => Some(IsoDefaults {
            kc1_1: 1800.0,
            mc: 0.25,
            vc_milling: 180.0,
            vc_turning: 200.0,
            vc_drilling: 80.0,
            fz_milling: 0.08,
            fn_turning: 0.22,
            fn_drilling: 0.14,
        }),
        "M" => Some(IsoDefaults {
            kc1_1: 2100.0,
            mc: 0.25,
            vc_milling: 120.0,
            vc_turning: 140.0,
            vc_drilling: 55.0,
            fz_milling: 0.06,
            fn_turning: 0.18,
            fn_drilling: 0.11,
        }),
        "K" => Some(IsoDefaults {
            kc1_1: 1200.0,
            mc: 0.25,
            vc_milling: 200.0,
            vc_turning: 220.0,
            vc_drilling: 90.0,
            fz_milling: 0.10,
            fn_turning: 0.25,
            fn_drilling: 0.16,
        }),
        "N" => Some(IsoDefaults {
            kc1_1: 700.0,
            mc: 0.23,
            vc_milling: 450.0,
            vc_turning: 500.0,
            vc_drilling: 180.0,
            fz_milling: 0.12,
            fn_turning: 0.28,
            fn_drilling: 0.20,
        }),
        "S" => Some(IsoDefaults {
            kc1_1: 2800.0,
            mc: 0.26,
            vc_milling: 45.0,
            vc_turning: 55.0,
            vc_drilling: 25.0,
            fz_milling: 0.05,
            fn_turning: 0.12,
            fn_drilling: 0.08,
        }),
        "H" => Some(IsoDefaults {
            kc1_1: 3200.0,
            mc: 0.26,
            vc_milling: 75.0,
            vc_turning: 90.0,
            vc_drilling: 35.0,
            fz_milling: 0.04,
            fn_turning: 0.10,
            fn_drilling: 0.06,
        }),
        _ => None,
    }
}

fn validate_pos(name: &str, v: f64) -> Result<f64, String> {
    if !v.is_finite() || v <= 0.0 {
        return Err(format!("{name} must be a positive finite number"));
    }
    Ok(v)
}

fn handle_json(raw: &str) -> String {
    let input: Input = match serde_json::from_str(raw) {
        Ok(v) => v,
        Err(e) => return encode_err(&format!("invalid input JSON: {e}")),
    };

    let op = input.operation.trim().to_ascii_lowercase();
    if op != "milling" && op != "turning" && op != "drilling" {
        return encode_err("operation must be one of: milling, turning, drilling");
    }

    let iso = input.iso_group.trim().to_ascii_uppercase();
    let defaults = match iso_defaults(&iso) {
        Some(d) => d,
        None => return encode_err("iso_group must be one of: P, M, K, N, S, H"),
    };

    let d = match validate_pos("tool_diameter_mm", input.tool_diameter_mm) {
        Ok(v) => v,
        Err(e) => return encode_err(&e),
    };

    let max_rpm = match input.machine_max_rpm {
        Some(v) => match validate_pos("machine_max_rpm", v) {
            Ok(x) => x,
            Err(e) => return encode_err(&e),
        },
        None => 12000.0,
    };

    let max_power_kw = match input.machine_power_kw {
        Some(v) => match validate_pos("machine_power_kw", v) {
            Ok(x) => x,
            Err(e) => return encode_err(&e),
        },
        None => 15.0,
    };

    let default_vc = match op.as_str() {
        "milling" => defaults.vc_milling,
        "turning" => defaults.vc_turning,
        _ => defaults.vc_drilling,
    };
    let vc = match input.vc_m_min {
        Some(v) => match validate_pos("vc_m_min", v) {
            Ok(x) => x,
            Err(e) => return encode_err(&e),
        },
        None => default_vc,
    };

    let default_teeth = match op.as_str() {
        "milling" => 4,
        "drilling" => 2,
        _ => 1,
    };
    let teeth = input.teeth.unwrap_or(default_teeth);
    if teeth == 0 {
        return encode_err("teeth must be >= 1");
    }

    if let Some(v) = input.fz_mm {
        if let Err(e) = validate_pos("fz_mm", v) {
            return encode_err(&e);
        }
    }
    if let Some(v) = input.fn_mm_rev {
        if let Err(e) = validate_pos("fn_mm_rev", v) {
            return encode_err(&e);
        }
    }

    let mut warnings: Vec<String> = Vec::new();

    let raw_rpm = (1000.0 * vc) / (PI * d);
    let rpm_u64 = if raw_rpm > max_rpm {
        let clamped = max_rpm.floor().max(1.0) as u64;
        warnings.push(format!(
            "Spindle RPM clamped from {:.0} to machine_max_rpm ({clamped})",
            raw_rpm
        ));
        clamped
    } else {
        raw_rpm.round().max(1.0) as u64
    };
    let rpm_f = rpm_u64 as f64;
    let effective_vc = (PI * d * rpm_f) / 1000.0;

    let (feed_mm_rev, hm_mm) = match op.as_str() {
        "milling" => {
            let fn_rev = if let Some(fn_val) = input.fn_mm_rev {
                fn_val
            } else {
                let fz = input.fz_mm.unwrap_or(defaults.fz_milling);
                fz * (teeth as f64)
            };
            let fz_eff = fn_rev / (teeth as f64);
            let ae_raw = match input.ae_mm {
                Some(v) => match validate_pos("ae_mm", v) {
                    Ok(x) => x,
                    Err(e) => return encode_err(&e),
                },
                None => d * 0.5,
            };
            let ae_clamped = if ae_raw > d {
                warnings.push(format!(
                    "Radial depth ae_mm ({ae_raw:.2}) exceeds tool_diameter_mm ({d:.2})"
                ));
                d
            } else {
                ae_raw
            };
            let hm = fz_eff * (ae_clamped / d).sqrt();
            (fn_rev, hm)
        }
        "turning" => {
            let fn_rev = input
                .fn_mm_rev
                .or(input.fz_mm)
                .unwrap_or(defaults.fn_turning);
            (fn_rev, fn_rev)
        }
        _ => {
            // drilling
            let fn_rev = if let Some(fn_val) = input.fn_mm_rev {
                fn_val
            } else if let Some(fz_val) = input.fz_mm {
                fz_val * (teeth as f64)
            } else {
                defaults.fn_drilling
            };
            (fn_rev, fn_rev / (teeth as f64))
        }
    };

    let feed_mm_min = feed_mm_rev * rpm_f;

    let mrr_cm3_min = match op.as_str() {
        "milling" => {
            let ap = match input.ap_mm {
                Some(v) => match validate_pos("ap_mm", v) {
                    Ok(x) => x,
                    Err(e) => return encode_err(&e),
                },
                None => 2.0,
            };
            let ae = input.ae_mm.unwrap_or(d * 0.5).min(d);
            (ap * ae * feed_mm_min) / 1000.0
        }
        "turning" => {
            let ap = match input.ap_mm {
                Some(v) => match validate_pos("ap_mm", v) {
                    Ok(x) => x,
                    Err(e) => return encode_err(&e),
                },
                None => 2.0,
            };
            effective_vc * ap * feed_mm_rev
        }
        _ => {
            // drilling: full cross-section pi * D^2 / 4
            if let Some(v) = input.ap_mm {
                if let Err(e) = validate_pos("ap_mm", v) {
                    return encode_err(&e);
                }
            }
            (PI * d * d * 0.25) * feed_mm_min / 1000.0
        }
    };

    let hm_clamped = hm_mm.clamp(0.03, 1.0);
    let kc = defaults.kc1_1 * hm_clamped.powf(-defaults.mc);
    let drivetrain_eta = 0.85;
    let cutting_power_kw = (mrr_cm3_min * kc) / (60_000.0 * drivetrain_eta);
    let spindle_torque_nm = (9550.0 * cutting_power_kw) / rpm_f;
    let power_utilization_pct = (cutting_power_kw / max_power_kw) * 100.0;

    if power_utilization_pct > 100.0 {
        warnings.push(format!(
            "Spindle power overload: required {:.2} kW exceeds machine_power_kw {:.2} kW ({:.1}%)",
            cutting_power_kw, max_power_kw, power_utilization_pct
        ));
    } else if power_utilization_pct > 85.0 {
        warnings.push(format!(
            "High spindle load: {:.1}% of machine_power_kw ({:.2}/{:.2} kW)",
            power_utilization_pct, cutting_power_kw, max_power_kw
        ));
    }

    serde_json::to_string(&OkOut {
        ok: true,
        operation: op,
        iso_group: iso,
        spindle_rpm: rpm_u64,
        effective_vc_m_min: round2(effective_vc),
        feed_mm_rev: round3(feed_mm_rev),
        feed_mm_min: round2(feed_mm_min),
        mrr_cm3_min: round2(mrr_cm3_min),
        cutting_power_kw: round3(cutting_power_kw),
        spindle_torque_nm: round2(spindle_torque_nm),
        power_utilization_pct: round2(power_utilization_pct),
        warnings,
    })
    .unwrap_or_else(|e| encode_err(&format!("serialize error: {e}")))
}

use serde::{Deserialize, Serialize};
use std::f64::consts::PI;

#[derive(Deserialize)]
struct Input {
    shape: String,
    material: String,
    #[serde(default)]
    density_g_cm3: Option<f64>,
    #[serde(default)]
    diameter_mm: Option<f64>,
    #[serde(default)]
    inner_diameter_mm: Option<f64>,
    #[serde(default)]
    width_mm: Option<f64>,
    #[serde(default)]
    thickness_mm: Option<f64>,
    #[serde(default)]
    hex_s_mm: Option<f64>,
    length_mm: f64,
    #[serde(default = "default_allowance")]
    allowance_length_mm: f64,
    #[serde(default)]
    part_net_mass_kg: Option<f64>,
    #[serde(default = "default_batch")]
    batch_qty: u32,
}

fn default_allowance() -> f64 {
    5.0
}

fn default_batch() -> u32 {
    1
}

#[derive(Serialize)]
struct OkOut {
    ok: bool,
    shape: String,
    material: String,
    density_g_cm3: f64,
    volume_cm3: f64,
    blank_mass_kg: f64,
    batch_qty: u32,
    batch_total_mass_kg: f64,
    chip_mass_kg: Option<f64>,
    kim: Option<f64>,
    kim_warning: Option<String>,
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

fn round4(v: f64) -> f64 {
    (v * 10000.0).round() / 10000.0
}

fn normalize_material(raw: &str) -> (&'static str, Option<f64>) {
    let norm = raw.trim().to_ascii_lowercase();
    match norm.as_str() {
        "steel_45" | "st45" | "45" => ("steel_45", Some(7.85)),
        "40x" | "40kh" => ("40x", Some(7.82)),
        "12x18n10t" | "12kh18n10t" => ("12x18n10t", Some(7.90)),
        "d16t" | "d16" => ("d16t", Some(2.78)),
        "br_azh9_4" | "brazh9-4" | "brazh9_4" => ("br_azh9_4", Some(7.50)),
        "sch20" | "sch_20" => ("sch20", Some(7.20)),
        "vt6" | "ti-6al-4v" => ("vt6", Some(4.43)),
        _ => {
            // Also check Cyrillic GOST designations
            let trimmed = raw.trim();
            match trimmed {
                "Сталь 45" | "сталь 45" | "Ст45" => ("steel_45", Some(7.85)),
                "40Х" | "40х" => ("40x", Some(7.82)),
                "12Х18Н10Т" | "12х18н10т" => ("12x18n10t", Some(7.90)),
                "Д16Т" | "д16т" => ("d16t", Some(2.78)),
                "БрАЖ9-4" | "браж9-4" => ("br_azh9_4", Some(7.50)),
                "СЧ20" | "сч20" => ("sch20", Some(7.20)),
                "ВТ6" | "вт6" => ("vt6", Some(4.43)),
                _ => ("custom", None),
            }
        }
    }
}

fn require_pos(name: &str, opt: Option<f64>) -> Result<f64, String> {
    let v = opt.ok_or_else(|| format!("{name} is required for this shape"))?;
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

    if !input.length_mm.is_finite() || input.length_mm <= 0.0 {
        return encode_err("length_mm must be a positive finite number");
    }
    if !input.allowance_length_mm.is_finite() || input.allowance_length_mm < 0.0 {
        return encode_err("allowance_length_mm must be a non-negative finite number");
    }
    if input.batch_qty == 0 {
        return encode_err("batch_qty must be >= 1");
    }

    let shape = input.shape.trim().to_ascii_lowercase();
    let total_len_mm = input.length_mm + input.allowance_length_mm;

    let area_mm2 = match shape.as_str() {
        "round_bar" => {
            let d = match require_pos("diameter_mm", input.diameter_mm) {
                Ok(v) => v,
                Err(e) => return encode_err(&e),
            };
            PI * d * d * 0.25
        }
        "tube" => {
            let od = match require_pos("diameter_mm", input.diameter_mm) {
                Ok(v) => v,
                Err(e) => return encode_err(&e),
            };
            let id = input
                .inner_diameter_mm
                .ok_or_else(|| "inner_diameter_mm is required for tube".to_string());
            let id = match id {
                Ok(v) => {
                    if !v.is_finite() || v < 0.0 || v >= od {
                        return encode_err(
                            "inner_diameter_mm must satisfy 0 <= inner_diameter_mm < diameter_mm",
                        );
                    }
                    v
                }
                Err(e) => return encode_err(&e),
            };
            PI * (od * od - id * id) * 0.25
        }
        "plate" => {
            let w = match require_pos("width_mm", input.width_mm) {
                Ok(v) => v,
                Err(e) => return encode_err(&e),
            };
            let t = match require_pos("thickness_mm", input.thickness_mm) {
                Ok(v) => v,
                Err(e) => return encode_err(&e),
            };
            w * t
        }
        "hex" => {
            let s = match require_pos("hex_s_mm", input.hex_s_mm) {
                Ok(v) => v,
                Err(e) => return encode_err(&e),
            };
            (3.0_f64.sqrt() / 2.0) * s * s
        }
        _ => {
            return encode_err("shape must be one of: round_bar, tube, plate, hex");
        }
    };

    let (norm_mat, gost_density) = normalize_material(&input.material);
    let density = match input.density_g_cm3 {
        Some(d) => {
            if !d.is_finite() || d <= 0.0 {
                return encode_err("density_g_cm3 must be a positive finite number");
            }
            d
        }
        None => match gost_density {
            Some(d) => d,
            None => {
                return encode_err(&format!(
                    "unknown material '{}' (supported: steel_45, 40x, 12x18n10t, d16t, br_azh9_4, sch20, vt6) and no density_g_cm3 provided",
                    input.material
                ));
            }
        },
    };
    let material_out = if norm_mat == "custom" {
        input.material.trim().to_string()
    } else {
        norm_mat.to_string()
    };

    let volume_cm3 = (area_mm2 * total_len_mm) / 1000.0;
    let blank_mass_kg = (volume_cm3 * density) / 1000.0;
    let batch_total_mass_kg = blank_mass_kg * (input.batch_qty as f64);

    let (chip_mass_kg, kim, kim_warning) = match input.part_net_mass_kg {
        Some(net) => {
            if !net.is_finite() || net <= 0.0 {
                return encode_err("part_net_mass_kg must be a positive finite number");
            }
            if net > blank_mass_kg {
                return encode_err(&format!(
                    "part_net_mass_kg ({net:.4} kg) exceeds blank_mass_kg ({blank_mass_kg:.4} kg)"
                ));
            }
            let chip = (blank_mass_kg - net).max(0.0);
            let k = net / blank_mass_kg;
            let warn = if k < 0.40 {
                Some(format!(
                    "Low KIM ({:.2}): {:.0}% of blank becomes chips; consider tube, forging, or near-net-shape blank",
                    k,
                    (1.0 - k) * 100.0
                ))
            } else {
                None
            };
            (Some(round4(chip)), Some(round4(k)), warn)
        }
        None => (None, None, None),
    };

    serde_json::to_string(&OkOut {
        ok: true,
        shape,
        material: material_out,
        density_g_cm3: round3(density),
        volume_cm3: round3(volume_cm3),
        blank_mass_kg: round4(blank_mass_kg),
        batch_qty: input.batch_qty,
        batch_total_mass_kg: round4(batch_total_mass_kg),
        chip_mass_kg,
        kim,
        kim_warning,
    })
    .unwrap_or_else(|e| encode_err(&format!("serialize error: {e}")))
}

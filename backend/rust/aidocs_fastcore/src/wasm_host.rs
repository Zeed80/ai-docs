//! Deterministic air-gapped WebAssembly plugin sandbox (`wasmi`, Package R3b).
//!
//! Runs untrusted industrial `.wasm` plugins (CNC postprocessors, cutting-regime /
//! tolerance calculators, custom supplier parsers) with:
//! - exact CPU instruction metering (`consume_fuel`),
//! - strict linear memory cap (`StoreLimitsBuilder::memory_size`),
//! - ZERO host WASI/network/filesystem imports.
//!
//! Guest ABI:
//!   - `memory`: exported linear memory
//!   - `alloc(len: i32) -> i32`: allocate `len` bytes for UTF-8 JSON input
//!   - `run(ptr: i32, len: i32) -> i64`: return `((out_ptr as u64) << 32) | (out_len as u64)`

use serde::Serialize;
use wasmi::{Config, Engine, Linker, Module, Store, StoreLimits, StoreLimitsBuilder};

const MAX_WASM_MODULE_BYTES: usize = 16 * 1024 * 1024;
const MAX_OUTPUT_JSON_BYTES: usize = 4 * 1024 * 1024;

#[derive(Serialize)]
struct WasmExecResult {
    output: serde_json::Value,
    fuel_consumed: u64,
}

struct HostState {
    limits: StoreLimits,
}

/// Compile WebAssembly Text Format (`.wat`) into binary `.wasm` bytes.
pub fn compile_wat_to_wasm(wat_source: &str) -> Result<Vec<u8>, String> {
    wat::parse_str(wat_source).map_err(|e| format!("wat_compile_error: {e}"))
}

/// Execute a `.wasm` plugin in a strictly metered, air-gapped `wasmi` sandbox.
pub fn execute_wasm_plugin(
    wasm_bytes: &[u8],
    input_json: &str,
    fuel_limit: u64,
    max_memory_bytes: usize,
) -> Result<String, String> {
    if wasm_bytes.is_empty() {
        return Err("wasm_empty_module".to_string());
    }
    if wasm_bytes.len() > MAX_WASM_MODULE_BYTES {
        return Err("wasm_module_too_large".to_string());
    }
    if fuel_limit == 0 {
        return Err("wasm_fuel_limit_must_be_positive".to_string());
    }

    // Validate input JSON before allocating guest memory.
    let _: serde_json::Value =
        serde_json::from_str(input_json).map_err(|e| format!("invalid_input_json: {e}"))?;

    let mut config = Config::default();
    config.consume_fuel(true);
    let engine = Engine::new(&config);

    let module =
        Module::new(&engine, wasm_bytes).map_err(|e| format!("wasm_invalid_module: {e}"))?;

    let limits = StoreLimitsBuilder::new()
        .memory_size(max_memory_bytes)
        .instances(1)
        .tables(4)
        .memories(1)
        .build();

    let mut store = Store::new(&engine, HostState { limits });
    store.limiter(|state| &mut state.limits);
    store
        .set_fuel(fuel_limit)
        .map_err(|e| format!("wasm_set_fuel_failed: {e}"))?;

    // Empty linker: zero WASI, zero network, zero filesystem syscalls.
    let linker = <Linker<HostState>>::new(&engine);
    let instance = linker
        .instantiate(&mut store, &module)
        .map_err(|e| format!("wasm_instantiate_failed: {e}"))?
        .start(&mut store)
        .map_err(|e| format!("wasm_start_failed: {e}"))?;

    let memory = instance
        .get_memory(&store, "memory")
        .ok_or_else(|| "abi_missing_export:memory".to_string())?;
    let alloc = instance
        .get_typed_func::<i32, i32>(&store, "alloc")
        .map_err(|_| "abi_missing_export:alloc".to_string())?;
    let run = instance
        .get_typed_func::<(i32, i32), i64>(&store, "run")
        .map_err(|_| "abi_missing_export:run".to_string())?;

    let input_bytes = input_json.as_bytes();
    let in_len = i32::try_from(input_bytes.len()).map_err(|_| "input_too_large".to_string())?;
    let in_ptr = alloc
        .call(&mut store, in_len)
        .map_err(|e| classify_trap("alloc", e))?;
    if in_ptr < 0 {
        return Err("wasm_alloc_failed".to_string());
    }

    memory
        .write(&mut store, in_ptr as usize, input_bytes)
        .map_err(|e| format!("wasm_memory_write_failed: {e}"))?;

    let packed = run
        .call(&mut store, (in_ptr, in_len))
        .map_err(|e| classify_trap("run", e))?;

    let out_ptr = ((packed as u64) >> 32) as usize;
    let out_len = ((packed as u64) & 0xFFFF_FFFF) as usize;
    if out_len > MAX_OUTPUT_JSON_BYTES {
        return Err("wasm_output_too_large".to_string());
    }

    let mut out_bytes = vec![0u8; out_len];
    memory
        .read(&store, out_ptr, &mut out_bytes)
        .map_err(|e| format!("wasm_memory_read_failed: {e}"))?;

    let output: serde_json::Value =
        serde_json::from_slice(&out_bytes).map_err(|e| format!("invalid_output_json: {e}"))?;

    let fuel_remaining = store.get_fuel().unwrap_or(0);
    let fuel_consumed = fuel_limit.saturating_sub(fuel_remaining);

    serde_json::to_string(&WasmExecResult {
        output,
        fuel_consumed,
    })
    .map_err(|e| format!("json_serialize_error: {e}"))
}

fn classify_trap(stage: &str, err: wasmi::Error) -> String {
    let msg = err.to_string();
    let lower = msg.to_ascii_lowercase();
    if lower.contains("fuel") {
        format!("fuel_exhausted:{stage}")
    } else if lower.contains("memory") || lower.contains("out of bounds") {
        format!("memory_limit_exceeded:{stage}:{msg}")
    } else {
        format!("wasm_trap:{stage}:{msg}")
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const ECHO_WAT: &str = r#"
    (module
      (memory (export "memory") 1)
      (global $bump (mut i32) (i32.const 1024))
      (func (export "alloc") (param $len i32) (result i32)
        (local $ptr i32)
        (local.set $ptr (global.get $bump))
        (global.set $bump (i32.add (local.get $ptr) (local.get $len)))
        (local.get $ptr)
      )
      (func (export "run") (param $ptr i32) (param $len i32) (result i64)
        (i64.or
          (i64.shl (i64.extend_i32_u (local.get $ptr)) (i64.const 32))
          (i64.extend_i32_u (local.get $len))
        )
      )
    )"#;

    const LOOP_WAT: &str = r#"
    (module
      (memory (export "memory") 1)
      (func (export "alloc") (param $len i32) (result i32) (i32.const 1024))
      (func (export "run") (param $ptr i32) (param $len i32) (result i64)
        (loop $inf (br $inf))
        (i64.const 0)
      )
    )"#;

    #[test]
    fn test_wasm_echo_and_fuel_metering() {
        let wasm = compile_wat_to_wasm(ECHO_WAT).expect("compile wat");
        let res = execute_wasm_plugin(&wasm, r#"{"rpm": 3200, "feed": 0.15}"#, 100_000, 1024 * 1024)
            .expect("run wasm");
        let v: serde_json::Value = serde_json::from_str(&res).unwrap();
        assert_eq!(v["output"]["rpm"], 3200);
        assert!(v["fuel_consumed"].as_u64().unwrap() > 0);
    }

    #[test]
    fn test_wasm_infinite_loop_hits_fuel_limit() {
        let wasm = compile_wat_to_wasm(LOOP_WAT).expect("compile wat");
        let err = execute_wasm_plugin(&wasm, "{}", 5_000, 1024 * 1024).unwrap_err();
        assert!(err.starts_with("fuel_exhausted"), "unexpected err: {err}");
    }
}

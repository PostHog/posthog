use std::time::{Duration, Instant};

use hogvm::{assert_native_arguments_fit, ExecutionContext, HogVM, Program, StepOutcome};
use serde_json::Value;

use crate::exec::{error_result, HogExecResult};

/// The TypeScript VM's `DEFAULT_TIMEOUT_MS`, which every CDP filter runs under.
pub const DEFAULT_FILTER_TIMEOUT_MS: f64 = 5000.0;

/// The TypeScript VM's `DEFAULT_MAX_MEMORY`.
pub const FILTER_MEMORY_LIMIT_BYTES: usize = 64 * 1024 * 1024;

/// The TypeScript VM reads its clock every 32 ops and on every call.
const DEADLINE_CHECK_MASK: u64 = 31;

pub fn run_filters(
    programs: Vec<Result<Program, String>>,
    globals: Value,
    timeout_ms: f64,
) -> Vec<HogExecResult> {
    let mut globals = Some(globals);
    // One context for the whole event, so the globals are not copied once per program.
    let mut context: Option<ExecutionContext> = None;
    programs
        .into_iter()
        .map(|program| {
            let program = match program {
                Ok(program) => program,
                Err(e) => return error_result(&e, 0.0),
            };
            let context = match context.as_mut() {
                Some(context) => {
                    context.set_program(program);
                    context
                }
                None => context.insert(filter_context(
                    program,
                    globals.take().expect("globals move into the first context"),
                )),
            };
            run_bounded(context, timeout_ms)
        })
        .collect()
}

fn filter_context(program: Program, globals: Value) -> ExecutionContext {
    // Coercing comparisons are the TypeScript VM's semantics. Filters get the STL only: the
    // TypeScript filter path registers no host functions either.
    ExecutionContext::with_defaults(program)
        .with_globals(globals)
        .with_coercing_comparisons()
        .with_max_heap_size(FILTER_MEMORY_LIMIT_BYTES)
        .with_max_steps(usize::MAX)
}

fn run_bounded(context: &ExecutionContext, timeout_ms: f64) -> HogExecResult {
    let start = Instant::now();
    let outcome = drive(context, start, timeout_ms);
    let duration_us = start.elapsed().as_secs_f64() * 1_000_000.0;
    match outcome {
        Ok(value) => HogExecResult {
            result: Some(value),
            error: None,
            duration_us,
            logs: Vec::new(),
            logs_truncated: false,
        },
        Err(error) => error_result(&error, duration_us),
    }
}

fn drive(context: &ExecutionContext, start: Instant, timeout_ms: f64) -> Result<Value, String> {
    let deadline = Duration::try_from_secs_f64(timeout_ms.max(0.0) / 1000.0)
        .ok()
        .and_then(|timeout| start.checked_add(timeout));
    let within_deadline = |ops: u64| match deadline {
        Some(deadline) if Instant::now() > deadline => Err(format!(
            "Execution timed out after {} seconds. Performed {ops} ops.",
            timeout_ms / 1000.0
        )),
        _ => Ok(()),
    };

    let mut vm = context.to_vm().map_err(|e| e.to_string())?;
    let mut ops: u64 = 0;
    loop {
        match vm.step().map_err(|e| e.to_string())? {
            StepOutcome::Continue => {
                ops += 1;
                if ops & DEADLINE_CHECK_MASK == 0 {
                    within_deadline(ops)?;
                    within_memory(&vm)?;
                }
            }
            StepOutcome::NativeCall(name, args) => {
                ops += 1;
                within_deadline(ops)?;
                // No clock runs inside a native call, so the text it can read is bounded first.
                assert_native_arguments_fit(&vm.heap, &args).map_err(|e| e.to_string())?;
                if name == "print" {
                    // The TypeScript filter path discards print output.
                    vm.push_stack(hogvm::HogLiteral::Null)
                        .map_err(|e| e.to_string())?;
                } else {
                    context
                        .execute_native_function_call(&mut vm, &name, args)
                        .map_err(|e| e.to_string())?;
                }
                within_memory(&vm)?;
            }
            StepOutcome::Finished(value) => return Ok(value),
        }
    }
}

// The heap limit alone misses strings on the stack, which `memory_bytes` counts.
fn within_memory(vm: &HogVM) -> Result<(), String> {
    let used = vm.memory_bytes();
    if used > FILTER_MEMORY_LIMIT_BYTES {
        return Err(format!(
            "Memory limit of {FILTER_MEMORY_LIMIT_BYTES} bytes exceeded. Tried to allocate {used} bytes."
        ));
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use serde_json::json;

    use super::*;
    use crate::exec::build_program;

    fn program(tokens: Value) -> Result<Program, String> {
        let Value::Array(tokens) = tokens else {
            unreachable!("test programs are arrays")
        };
        build_program(tokens)
    }

    // globals.name == <value>
    fn name_equals(value: &str) -> Result<Program, String> {
        program(json!(["_H", 1, 32, value, 32, "name", 1, 1, 11, 38]))
    }

    #[test]
    fn evaluates_each_program_against_the_same_globals_in_order() {
        let results = run_filters(
            vec![
                name_equals("a"),
                program(json!(["not bytecode"])),
                name_equals("b"),
            ],
            json!({ "name": "a" }),
            DEFAULT_FILTER_TIMEOUT_MS,
        );

        assert_eq!(results[0].result, Some(json!(true)));
        assert!(results[1]
            .error
            .as_deref()
            .unwrap()
            .starts_with("invalid program"));
        assert_eq!(results[2].result, Some(json!(false)));
    }

    #[test]
    fn a_program_past_its_deadline_errors_and_the_next_program_still_runs() {
        // JUMP -2 jumps back to itself forever.
        let forever = program(json!(["_H", 1, 39, -2]));

        let results = run_filters(
            vec![forever, name_equals("a")],
            json!({ "name": "a" }),
            20.0,
        );

        let error = results[0].error.as_deref().unwrap();
        assert!(
            error.starts_with("Execution timed out after 0.02 seconds."),
            "{error}"
        );
        assert_eq!(results[1].result, Some(json!(true)));
    }

    #[test]
    fn strings_on_the_stack_count_against_the_memory_limit() {
        // loop { push globals.big }: every copy sits on the stack, none on the heap.
        let pushing = program(json!(["_H", 1, 32, "big", 1, 1, 39, -6]));
        let big = "x".repeat(1024 * 1024);

        let results = run_filters(vec![pushing], json!({ "big": big }), 60_000.0);

        let error = results[0].error.as_deref().unwrap();
        assert!(error.starts_with("Memory limit of"), "{error}");
    }

    #[test]
    fn print_returns_null_and_the_filter_continues() {
        // print('hello'); return true
        let printing = program(json!(["_H", 1, 32, "hello", 2, "print", 1, 35, 29, 38]));

        let results = run_filters(vec![printing], json!({}), DEFAULT_FILTER_TIMEOUT_MS);

        assert_eq!(results[0].error, None);
        assert_eq!(results[0].result, Some(json!(true)));
    }
}

use std::sync::{Arc, LazyLock};
use std::time::{Duration, Instant};

use hogvm::{
    assert_native_arguments_fit, ExecutionContext, HogVM, Program, RegexCache, StepOutcome,
};
use napi_derive::napi;
use serde_json::Value;

/// The TypeScript VM's `DEFAULT_TIMEOUT_MS`, which every CDP filter runs under.
pub const DEFAULT_FILTER_TIMEOUT_MS: f64 = 5000.0;

pub const FILTER_MEMORY_LIMIT_BYTES: usize = 64 * 1024 * 1024;

/// The TypeScript VM reads its clock every 32 ops and on every call.
const DEADLINE_CHECK_MASK: u64 = 31;

/// Filters build patterns from event text, so their compiled patterns stay out of the process-wide cache.
static FILTER_REGEXES: LazyLock<Arc<RegexCache>> =
    LazyLock::new(|| Arc::new(RegexCache::bounded(64, 128 * 1024)));

/// What a comparison needs from one filter. The returned value itself stays in Rust: it can be a large event property.
#[napi(object)]
pub struct FilterResult {
    pub matched: bool,
    /// The type of the returned value and its length when it has one, such as `String(5)`. Never the value.
    pub result_type: Option<String>,
    pub error: Option<String>,
    pub duration_us: f64,
}

/// One deadline for all the filters of an event, so one call cannot hold the event loop for the sum of their timeouts.
#[derive(Clone, Copy)]
pub struct EventBudget {
    deadline: Instant,
    ms: f64,
}

impl EventBudget {
    pub fn start(ms: f64) -> Option<Self> {
        let budget = Duration::try_from_secs_f64(ms.max(0.0) / 1000.0).ok()?;
        Some(Self {
            deadline: Instant::now().checked_add(budget)?,
            ms,
        })
    }

    pub fn is_spent(&self) -> bool {
        Instant::now() > self.deadline
    }

    /// The result of a program the spent budget never started.
    pub fn spent(&self) -> FilterResult {
        failed(format!("Event budget of {} ms spent", self.ms), 0.0)
    }

    /// The error of a program the budget stopped. A program that never started gets `spent` instead, so the costly one stands out.
    fn check(&self) -> Result<(), String> {
        if self.is_spent() {
            return Err(format!("Event budget of {} ms exceeded", self.ms));
        }
        Ok(())
    }
}

pub fn run_filters(
    programs: Vec<Result<Program, String>>,
    globals: Value,
    timeout_ms: f64,
    budget: Option<EventBudget>,
) -> Vec<FilterResult> {
    let mut globals = Some(globals);
    // One context for the whole event, so the globals are not copied once per program.
    let mut context: Option<ExecutionContext> = None;
    programs
        .into_iter()
        .map(|program| {
            if let Some(budget) = budget.filter(EventBudget::is_spent) {
                return budget.spent();
            }
            let program = match program {
                Ok(program) => program,
                Err(e) => return failed(e, 0.0),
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
            run_bounded(context, timeout_ms, budget)
        })
        .collect()
}

fn filter_context(program: Program, globals: Value) -> ExecutionContext {
    // The TypeScript filter path registers no host functions either, so filters get the STL only.
    ExecutionContext::with_defaults(program)
        .with_globals(globals)
        .with_coercing_comparisons()
        .with_max_heap_size(FILTER_MEMORY_LIMIT_BYTES)
        .with_regex_cache(FILTER_REGEXES.clone())
        .with_max_steps(usize::MAX)
}

fn run_bounded(
    context: &ExecutionContext,
    timeout_ms: f64,
    budget: Option<EventBudget>,
) -> FilterResult {
    let start = Instant::now();
    let outcome = drive(context, start, timeout_ms, budget);
    let duration_us = start.elapsed().as_secs_f64() * 1_000_000.0;
    match outcome {
        Ok(value) => FilterResult {
            matched: value == Value::Bool(true),
            result_type: Some(describe_json(&value)),
            error: None,
            duration_us,
        },
        Err(error) => failed(error, duration_us),
    }
}

fn failed(error: String, duration_us: f64) -> FilterResult {
    FilterResult {
        matched: false,
        result_type: None,
        error: Some(error),
        duration_us,
    }
}

fn describe_json(value: &Value) -> String {
    match value {
        Value::Null => "Null".to_string(),
        Value::Bool(_) => "Boolean".to_string(),
        Value::Number(_) => "Number".to_string(),
        Value::String(s) => format!("String({})", s.chars().count()),
        Value::Array(items) => format!("Array({})", items.len()),
        Value::Object(map) => format!("Object({})", map.len()),
    }
}

fn drive(
    context: &ExecutionContext,
    start: Instant,
    timeout_ms: f64,
    budget: Option<EventBudget>,
) -> Result<Value, String> {
    let deadline = Duration::try_from_secs_f64(timeout_ms.max(0.0) / 1000.0)
        .ok()
        .and_then(|timeout| start.checked_add(timeout));
    let within_deadline = |ops: u64| match deadline {
        Some(deadline) if Instant::now() > deadline => Err(format!(
            "Execution timed out after {} seconds. Performed {ops} ops.",
            timeout_ms / 1000.0
        )),
        _ => budget.map_or(Ok(()), |budget| budget.check()),
    };

    let mut vm = context.to_vm().map_err(|e| e.to_string())?;
    let mut ops: u64 = 0;
    loop {
        let step = match vm.step() {
            Ok(step) => step,
            Err(error) => {
                within_deadline(ops)?;
                return Err(error.to_string());
            }
        };
        match step {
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
                let fits = assert_native_arguments_fit(&vm.heap, &args);
                within_deadline(ops)?;
                fits.map_err(|e| e.to_string())?;
                let called = if name == "print" {
                    // The TypeScript filter path discards print output.
                    vm.push_stack(hogvm::HogLiteral::Null)
                } else {
                    context.execute_native_function_call(&mut vm, &name, args)
                };
                // A call that fails past the deadline is a timeout, so the budget counter sees it.
                within_deadline(ops)?;
                called.map_err(|e| e.to_string())?;
                within_memory(&vm)?;
            }
            StepOutcome::Finished(value) => {
                within_deadline(ops)?;
                return Ok(value);
            }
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

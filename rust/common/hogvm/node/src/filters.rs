use std::sync::{Arc, LazyLock};
use std::time::{Duration, Instant};

use hogvm::{
    assert_native_arguments_fit, ExecutionContext, HogLiteral, HogVM, HogValue, Program,
    RegexCache, StepOutcome,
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

pub const MAX_TRACED_STEPS: usize = 10_000;

#[napi(object)]
pub struct FilterTraceStep {
    pub chunk: String,
    /// The instruction's position in its chunk, counted like the TypeScript VM: header included.
    pub ip: u32,
    pub op: String,
    pub operands: Vec<String>,
    pub produced: Option<String>,
}

#[napi(object)]
pub struct FilterTrace {
    /// `finished`, `error`, `timeout` or `trace_limit`. Only after `error` is the last step the one that failed.
    pub stop: String,
    pub steps: Vec<FilterTraceStep>,
}

#[derive(Default)]
struct StepValues {
    operands: Vec<String>,
    produced: Option<String>,
}

pub fn trace_filter(
    program: Result<Program, String>,
    globals: Value,
    start: Instant,
    timeout_ms: f64,
) -> FilterTrace {
    let failed = || FilterTrace {
        stop: "error".to_string(),
        steps: Vec::new(),
    };
    let context = match program {
        Ok(program) => filter_context(program, globals).with_telemetry(),
        Err(_) => return failed(),
    };
    let Ok(mut vm) = context.to_vm() else {
        return failed();
    };
    // Converting the globals can spend the whole deadline, which then holds before the first step.
    let timed_out = Duration::try_from_secs_f64(timeout_ms.max(0.0) / 1000.0)
        .ok()
        .and_then(|timeout| start.checked_add(timeout))
        .is_some_and(|deadline| Instant::now() > deadline);
    if timed_out {
        return FilterTrace {
            stop: "timeout".to_string(),
            steps: Vec::new(),
        };
    }
    let mut values = Vec::new();
    let outcome = drive(
        &mut vm,
        &context,
        start,
        timeout_ms,
        None,
        Some(&mut values),
    );
    // A step that fails has a telemetry entry but no values, so the last entry can lack them.
    let mut values = values.into_iter();
    let steps = vm
        .telemetry()
        .iter()
        .map(|entry| {
            let StepValues { operands, produced } = values.next().unwrap_or_default();
            FilterTraceStep {
                chunk: entry[1].as_str().unwrap_or_default().to_string(),
                ip: entry[2].as_u64().unwrap_or_default() as u32,
                op: entry[3].as_str().unwrap_or_default().to_string(),
                operands,
                produced,
            }
        })
        .collect();
    let stop = match outcome {
        Ok(_) => "finished",
        Err(Halt::Error(_)) => "error",
        Err(Halt::Timeout(_)) => "timeout",
        Err(Halt::TraceLimit) => "trace_limit",
    };
    FilterTrace {
        stop: stop.to_string(),
        steps,
    }
}

fn run_bounded(
    context: &ExecutionContext,
    timeout_ms: f64,
    budget: Option<EventBudget>,
) -> FilterResult {
    let start = Instant::now();
    let outcome = context
        .to_vm()
        .map_err(|e| e.to_string())
        .and_then(|mut vm| {
            drive(&mut vm, context, start, timeout_ms, budget, None).map_err(Halt::into_message)
        });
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

/// Why a run stopped short of a value. A trace reads the kind; a plain run only needs the message.
enum Halt {
    Error(String),
    Timeout(String),
    TraceLimit,
}

impl Halt {
    fn into_message(self) -> String {
        match self {
            Halt::Error(message) | Halt::Timeout(message) => message,
            Halt::TraceLimit => format!("Trace limit of {MAX_TRACED_STEPS} steps reached"),
        }
    }
}

fn drive(
    vm: &mut HogVM,
    context: &ExecutionContext,
    start: Instant,
    timeout_ms: f64,
    budget: Option<EventBudget>,
    mut trace: Option<&mut Vec<StepValues>>,
) -> Result<Value, Halt> {
    let deadline = Duration::try_from_secs_f64(timeout_ms.max(0.0) / 1000.0)
        .ok()
        .and_then(|timeout| start.checked_add(timeout));
    let within_deadline = |ops: u64| match deadline {
        Some(deadline) if Instant::now() > deadline => Err(Halt::Timeout(format!(
            "Execution timed out after {} seconds. Performed {ops} ops.",
            timeout_ms / 1000.0
        ))),
        _ => budget.map_or(Ok(()), |budget| budget.check().map_err(Halt::Error)),
    };

    let mut ops: u64 = 0;
    loop {
        let mut operands = Vec::new();
        let step = match vm.step() {
            Ok(step) => step,
            Err(error) => {
                within_deadline(ops)?;
                return Err(Halt::Error(error.to_string()));
            }
        };
        match step {
            StepOutcome::Continue => {
                ops += 1;
                if ops & DEADLINE_CHECK_MASK == 0 {
                    within_deadline(ops)?;
                    within_memory(vm)?;
                }
            }
            StepOutcome::NativeCall(name, args) => {
                ops += 1;
                within_deadline(ops)?;
                // No clock runs inside a native call, so the text it can read is bounded first.
                let fits = assert_native_arguments_fit(&vm.heap, &args);
                within_deadline(ops)?;
                fits.map_err(|e| Halt::Error(e.to_string()))?;
                if trace.is_some() {
                    operands = args.iter().map(|arg| describe(vm, arg)).collect();
                    within_deadline(ops)?;
                }
                let called = if name == "print" {
                    // The TypeScript filter path discards print output.
                    vm.push_stack(HogLiteral::Null)
                } else {
                    context.execute_native_function_call(vm, &name, args)
                };
                if let Err(e) = called {
                    // Past the deadline this is a timeout. Otherwise it is the step a divergence points at, so it keeps its operand types.
                    if let Some(trace) = trace.as_deref_mut() {
                        trace.push(StepValues {
                            operands,
                            produced: None,
                        });
                    }
                    within_deadline(ops)?;
                    return Err(Halt::Error(e.to_string()));
                }
                within_deadline(ops)?;
                within_memory(vm)?;
            }
            StepOutcome::Finished(value) => {
                within_deadline(ops)?;
                return Ok(value);
            }
        }
        if let Some(trace) = trace.as_deref_mut() {
            let produced = vm.stack_top().map(|top| describe(vm, top));
            trace.push(StepValues { operands, produced });
            if trace.len() >= MAX_TRACED_STEPS {
                return Err(Halt::TraceLimit);
            }
        }
    }
}

/// A value's type, and its length when it has one. Never the value: traces get logged.
fn describe(vm: &HogVM, value: &HogValue) -> String {
    match value.deref(&vm.heap) {
        Ok(HogLiteral::String(s)) => format!("String({})", s.as_str().chars().count()),
        Ok(literal @ (HogLiteral::Array(items) | HogLiteral::Tuple(items))) => {
            format!("{}({})", literal.type_name(), items.len())
        }
        Ok(HogLiteral::Object(map)) => format!("Object({})", map.len()),
        Ok(literal) => literal.type_name().to_string(),
        Err(_) => "Reference".to_string(),
    }
}

// The heap limit alone misses strings on the stack, which `memory_bytes` counts.
fn within_memory(vm: &HogVM) -> Result<(), Halt> {
    let used = vm.memory_bytes();
    if used > FILTER_MEMORY_LIMIT_BYTES {
        return Err(Halt::Error(format!(
            "Memory limit of {FILTER_MEMORY_LIMIT_BYTES} bytes exceeded. Tried to allocate {used} bytes."
        )));
    }
    Ok(())
}

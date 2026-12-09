//! Rust HogVM exposed to Node via napi-rs, for executing ingestion transformations.
//!
//! Two entry points: `executeSync` runs one (bytecode, globals) pair synchronously on the calling
//! thread — the per-event execution path, matching the Node VM's synchronous exec with no
//! threadpool round-trip. `executeBatch` runs one program against many event-globals, crossing
//! the FFI boundary once per batch, off the JS event loop (libuv worker via `AsyncTask`), and can
//! fan out over a rayon thread pool.
//!
//! Transformation host functions (`geoipLookup`, `cleanNullValues`, `isKnownBotUserAgent`,
//! `isKnownBotIp`) mirror `nodejs/src/cdp/hog-transformations/transformation-functions.ts`; call
//! `init` once with the mmdb path and bot lists before executing. A host function this binding
//! can't support fails the execution with an `unsupported_ext_fn:<name>` error so the caller can
//! fall back to the Node VM. A panic on the Rust side surfaces as a thrown error or a rejected
//! promise, never an abort, so the caller can fall back for that too.

// jemalloc: the interpreter's small-allocation churn was a measured ~33% of self-time under
// glibc malloc. Not via `common_alloc`: node dlopens this cdylib after its other native modules,
// and jemalloc's default initial-exec TLS then needs static TLS space the process may already
// have spent, failing the load with "cannot allocate memory in static TLS block". The
// `disable_initial_exec_tls` feature builds jemalloc with the global-dynamic TLS model instead.
#[global_allocator]
static GLOBAL: tikv_jemallocator::Jemalloc = tikv_jemallocator::Jemalloc;

mod exec;
mod ext_fns;
mod filters;
mod geoip;
mod logs;
mod user_agent;

#[cfg(not(feature = "noop"))]
use napi::bindgen_prelude::{AsyncTask, FromNapiValue};
use napi::Result as NapiResult;
#[cfg(not(feature = "noop"))]
use napi::{Env, JsUnknown, NapiRaw, Task};
use napi_derive::napi;
use serde_json::Value;

pub use exec::{
    build_program, run_batch, run_batch_program, run_batch_program_salvaged, run_batch_salvaged,
    HogExecResult, MARSHAL_ERROR_PREFIX,
};

#[napi(object)]
pub struct InitOptions {
    pub mmdb_path: Option<String>,
    pub known_bot_ua_list: Option<Vec<String>>,
    pub known_bot_ip_list: Option<Vec<String>>,
}

/// Load process-wide state for the transformation host functions. Idempotent; only the first call
/// takes effect.
#[napi]
pub fn init(options: InitOptions) -> NapiResult<()> {
    if let Some(path) = options.mmdb_path {
        geoip::init_geoip(&path).map_err(napi::Error::from_reason)?;
    }
    ext_fns::set_bot_lists(options.known_bot_ua_list, options.known_bot_ip_list);
    Ok(())
}

/// Run `f` and turn a panic into a napi error, which Node sees as a thrown error or a rejected
/// promise and answers with a Node VM fallback. Left to unwind, a panic reaches napi's
/// `extern "C"` wrapper or the libuv pool and aborts the whole ingestion worker.
fn catching_panics<T>(f: impl FnOnce() -> T) -> NapiResult<T> {
    std::panic::catch_unwind(std::panic::AssertUnwindSafe(f)).map_err(|panic| {
        let message = panic
            .downcast_ref::<String>()
            .cloned()
            .or_else(|| panic.downcast_ref::<&str>().map(|s| (*s).to_string()))
            .unwrap_or_default();
        napi::Error::new(
            napi::Status::GenericFailure,
            format!("rust panic: {message}"),
        )
    })
}

#[napi(object)]
pub struct ExecuteBatchOptions {
    /// Fan the batch out over a rayon thread pool instead of running sequentially.
    pub parallel: Option<bool>,
    /// Step budget per execution (the Rust VM has no wall-clock timeout).
    pub max_steps: Option<u32>,
}

#[cfg(not(feature = "noop"))]
pub struct ExecuteBatchTask {
    tokens: Vec<Value>,
    events: Vec<Result<Value, String>>,
    parallel: bool,
    max_steps: Option<usize>,
}

// The `noop` test build strips the generated ToNapiValue impls the Task bound needs; tests
// exercise `run_batch`/`run_batch_salvaged` directly.
#[cfg(not(feature = "noop"))]
impl Task for ExecuteBatchTask {
    type Output = Vec<HogExecResult>;
    type JsValue = Vec<HogExecResult>;

    fn compute(&mut self) -> NapiResult<Self::Output> {
        let tokens = std::mem::take(&mut self.tokens);
        let events = std::mem::take(&mut self.events);
        catching_panics(|| run_batch_salvaged(&tokens, events, self.parallel, self.max_steps))
    }

    fn resolve(&mut self, _env: Env, output: Self::Output) -> NapiResult<Self::JsValue> {
        Ok(output)
    }
}

/// Run one Hog program (bytecode tokens) against many event-globals, off the JS event loop.
/// Returns one structured result per event, in input order. An event whose globals can't be
/// converted to JSON (e.g. NaN/Infinity numbers) gets a `marshal_error:`-prefixed error result
/// instead of rejecting the whole call.
#[cfg(not(feature = "noop"))]
#[napi(ts_return_type = "Promise<Array<HogExecResult>>")]
pub fn execute_batch(
    env: Env,
    program: Value,
    events: Vec<JsUnknown>,
    options: Option<ExecuteBatchOptions>,
) -> AsyncTask<ExecuteBatchTask> {
    let tokens = match program {
        Value::Array(tokens) => tokens,
        _ => Vec::new(),
    };
    // Convert on the JS thread (JS values can't cross to the worker), one event at a time so an
    // unrepresentable value poisons only its own event, not the batch. Must be the same strict
    // conversion `executeSync`'s arguments go through (throws on NaN/Infinity) — not
    // `Env::from_js_value`, which silently coerces non-finite numbers to null and would give
    // these events different semantics than the sync path's Node VM fallback.
    let events = events
        .into_iter()
        .map(|event| {
            // nosemgrep: rust.lang.security.unsafe-usage.unsafe-usage
            unsafe { Value::from_napi_value(env.raw(), event.raw()) }.map_err(|e| e.reason)
        })
        .collect();
    let (parallel, max_steps) = match options {
        Some(o) => (o.parallel.unwrap_or(false), o.max_steps.map(|m| m as usize)),
        None => (false, None),
    };
    AsyncTask::new(ExecuteBatchTask {
        tokens,
        events,
        parallel,
        max_steps,
    })
}

#[napi(object)]
pub struct ExecuteSyncOptions {
    /// Step budget for the execution (the Rust VM has no wall-clock timeout).
    pub max_steps: Option<u32>,
}

/// Run one Hog program against one event-globals synchronously on the calling thread. This is the
/// per-event execution path for ingestion transformations: it matches the Node VM's synchronous
/// exec, with no threadpool round-trip.
#[napi]
pub fn execute_sync(
    program: Value,
    globals: Value,
    options: Option<ExecuteSyncOptions>,
) -> NapiResult<HogExecResult> {
    let tokens = match program {
        Value::Array(tokens) => tokens,
        _ => Vec::new(),
    };
    let max_steps = options.and_then(|o| o.max_steps).map(|m| m as usize);
    catching_panics(|| {
        run_batch(&tokens, std::slice::from_ref(&globals), false, max_steps)
            .into_iter()
            .next()
            .expect("run_batch returns one result per event")
    })
}

// Programs registered by `registerProgram` are validated and token-decoded once and executed by
// handle, so the per-event cost is the globals crossing. Released slots are reused so the registry
// stays bounded. Callers own the handle lifecycle: executing a released handle is a caller bug. It
// errors as unknown, or runs the newer program once the slot is reused.
#[derive(Default)]
struct ProgramRegistry {
    slots: Vec<Option<Result<hogvm::Program, String>>>,
    free: Vec<u32>,
}

static REGISTERED_PROGRAMS: std::sync::RwLock<ProgramRegistry> =
    std::sync::RwLock::new(ProgramRegistry {
        slots: Vec::new(),
        free: Vec::new(),
    });

/// Invalid bytecode still gets a handle, and executions through it report the validation error.
#[napi]
pub fn register_program(program: Value) -> u32 {
    let tokens = match program {
        Value::Array(tokens) => tokens,
        _ => Vec::new(),
    };
    let built = exec::build_program(tokens);
    let mut registry = REGISTERED_PROGRAMS.write().expect("registry poisoned");
    if let Some(handle) = registry.free.pop() {
        registry.slots[handle as usize] = Some(built);
        return handle;
    }
    registry.slots.push(Some(built));
    (registry.slots.len() - 1) as u32
}

/// Releasing an unknown or already-released handle is a no-op, so a double release cannot push the
/// same slot onto the free list twice.
#[napi]
pub fn release_program(handle: u32) {
    let mut registry = REGISTERED_PROGRAMS.write().expect("registry poisoned");
    let Some(slot) = registry.slots.get_mut(handle as usize) else {
        return;
    };
    if slot.take().is_some() {
        registry.free.push(handle);
    }
}

// A registered Program clone is two Arc bumps; cloning out keeps the lock scope minimal.
fn get_registered(handle: u32) -> Result<hogvm::Program, String> {
    REGISTERED_PROGRAMS
        .read()
        .expect("registry poisoned")
        .slots
        .get(handle as usize)
        .cloned()
        .flatten()
        .unwrap_or_else(|| Err(format!("unknown program handle {handle}")))
}

#[napi]
pub fn execute_registered_sync(
    handle: u32,
    globals: Value,
    options: Option<ExecuteSyncOptions>,
) -> NapiResult<HogExecResult> {
    let max_steps = options.and_then(|o| o.max_steps).map(|m| m as usize);
    catching_panics(|| match get_registered(handle) {
        Ok(program) => {
            exec::run_batch_program(&program, std::slice::from_ref(&globals), false, max_steps)
                .into_iter()
                .next()
                .expect("one result per event")
        }
        Err(e) => exec::error_result(&e, 0.0),
    })
}

#[cfg(not(feature = "noop"))]
pub struct ExecuteRegisteredBatchTask {
    program: Result<hogvm::Program, String>,
    events: Vec<Result<Value, String>>,
    parallel: bool,
    max_steps: Option<usize>,
}

#[cfg(not(feature = "noop"))]
impl Task for ExecuteRegisteredBatchTask {
    type Output = Vec<HogExecResult>;
    type JsValue = Vec<HogExecResult>;

    fn compute(&mut self) -> NapiResult<Self::Output> {
        let events = std::mem::take(&mut self.events);
        catching_panics(|| {
            exec::run_batch_program_salvaged(&self.program, events, self.parallel, self.max_steps)
        })
    }

    fn resolve(&mut self, _env: Env, output: Self::Output) -> NapiResult<Self::JsValue> {
        Ok(output)
    }
}

#[cfg(not(feature = "noop"))]
#[napi(ts_return_type = "Promise<Array<HogExecResult>>")]
pub fn execute_registered_batch(
    env: Env,
    handle: u32,
    events: Vec<JsUnknown>,
    options: Option<ExecuteBatchOptions>,
) -> AsyncTask<ExecuteRegisteredBatchTask> {
    // Clone the program out on the JS thread so the task owns it: an eviction that releases the
    // handle after this call cannot pull the program out from under the running batch.
    let program = get_registered(handle);
    let events = events
        .into_iter()
        .map(|event| {
            // nosemgrep: rust.lang.security.unsafe-usage.unsafe-usage
            unsafe { Value::from_napi_value(env.raw(), event.raw()) }.map_err(|e| e.reason)
        })
        .collect();
    let (parallel, max_steps) = match options {
        Some(o) => (o.parallel.unwrap_or(false), o.max_steps.map(|m| m as usize)),
        None => (false, None),
    };
    AsyncTask::new(ExecuteRegisteredBatchTask {
        program,
        events,
        parallel,
        max_steps,
    })
}

#[napi(object)]
pub struct ExecuteFiltersOptions {
    pub timeout_ms: Option<f64>,
    pub budget_ms: Option<f64>,
}

#[cfg(not(feature = "noop"))]
#[napi]
pub fn execute_filters(
    env: Env,
    handles: Vec<u32>,
    globals: JsUnknown,
    options: Option<ExecuteFiltersOptions>,
) -> NapiResult<Vec<filters::FilterResult>> {
    run_registered_filters(
        handles,
        options,
        || {
            // The same strict conversion as a `Value` argument, run once the event budget started so its cost counts.
            // nosemgrep: rust.lang.security.unsafe-usage.unsafe-usage
            unsafe { Value::from_napi_value(env.raw(), globals.raw()) }
        },
        || discard_exception_left_by_a_getter(env),
    )
}

/// A getter that threw during conversion leaves its exception pending, and Node throws it in place of the results.
#[cfg(not(feature = "noop"))]
fn discard_exception_left_by_a_getter(env: Env) {
    let mut exception = std::ptr::null_mut();
    // nosemgrep: rust.lang.security.unsafe-usage.unsafe-usage
    unsafe { napi::sys::napi_get_and_clear_last_exception(env.raw(), &mut exception) };
}

pub fn run_registered_filters(
    handles: Vec<u32>,
    options: Option<ExecuteFiltersOptions>,
    globals: impl FnOnce() -> NapiResult<Value>,
    discard_conversion_error: impl FnOnce(),
) -> NapiResult<Vec<filters::FilterResult>> {
    let (timeout_ms, budget_ms) = match options {
        Some(o) => (o.timeout_ms, o.budget_ms),
        None => (None, None),
    };
    let timeout_ms = timeout_ms.unwrap_or(filters::DEFAULT_FILTER_TIMEOUT_MS);
    if let Some(budget_ms) = budget_ms.filter(|ms| !ms.is_finite() || *ms < 0.0) {
        return Err(napi::Error::from_reason(format!(
            "budgetMs must be a finite number of milliseconds, not {budget_ms}"
        )));
    }
    let budget = budget_ms.and_then(filters::EventBudget::start);
    // napi's conversion panics on a BigInt, and a panic must not unwind into Node.
    let converted = catching_panics(globals).and_then(|converted| converted);
    let globals = match (converted, budget.filter(filters::EventBudget::is_spent)) {
        (Ok(globals), _) => globals,
        // A conversion that fails after it spent the budget counts as the budget, so the shadow excludes it.
        (Err(_), Some(spent)) => {
            discard_conversion_error();
            return Ok(handles.iter().map(|_| spent.spent()).collect());
        }
        (Err(error), None) => return Err(error),
    };
    catching_panics(|| {
        let programs = handles.into_iter().map(get_registered).collect();
        filters::run_filters(programs, globals, timeout_ms, budget)
    })
}

#[napi(object)]
pub struct TraceFilterOptions {
    pub timeout_ms: Option<f64>,
}

#[cfg(not(feature = "noop"))]
#[napi]
pub fn trace_filter(
    env: Env,
    handle: u32,
    globals: JsUnknown,
    options: Option<TraceFilterOptions>,
) -> NapiResult<filters::FilterTrace> {
    run_trace_filter(handle, options, || {
        // nosemgrep: rust.lang.security.unsafe-usage.unsafe-usage
        unsafe { Value::from_napi_value(env.raw(), globals.raw()) }
    })
}

/// The trace deadline starts before the globals convert, as the event budget does in `run_registered_filters`.
pub fn run_trace_filter(
    handle: u32,
    options: Option<TraceFilterOptions>,
    globals: impl FnOnce() -> NapiResult<Value>,
) -> NapiResult<filters::FilterTrace> {
    let start = std::time::Instant::now();
    let timeout_ms = options
        .and_then(|o| o.timeout_ms)
        .unwrap_or(filters::DEFAULT_FILTER_TIMEOUT_MS);
    let globals = catching_panics(globals).and_then(|converted| converted)?;
    catching_panics(|| filters::trace_filter(get_registered(handle), globals, start, timeout_ms))
}

#[cfg(test)]
mod tests {
    use serde_json::json;

    use super::*;

    // The registry is process-global, so these tests must not run concurrently with each other:
    // they assert on which slot a registration lands in, and cargo runs tests in parallel threads.
    static REGISTRY_TEST_LOCK: std::sync::Mutex<()> = std::sync::Mutex::new(());

    fn registry_guard() -> std::sync::MutexGuard<'static, ()> {
        // A panicking test poisons the lock; the registry itself stays consistent, so recover
        // rather than cascading a failure into every other test in this module.
        REGISTRY_TEST_LOCK.lock().unwrap_or_else(|e| e.into_inner())
    }

    // "_H" header, version 1, push int 1, RETURN
    fn program(value: i64) -> Value {
        json!(["_H", 1, 33, value, 38])
    }

    #[test]
    fn a_panic_becomes_a_napi_error_instead_of_unwinding_into_node() {
        let error = catching_panics::<()>(|| panic!("boom {}", 1)).unwrap_err();
        assert_eq!(error.reason, "rust panic: boom 1");
        assert_eq!(catching_panics(|| 7).expect("no panic"), 7);
    }

    fn run_filters(
        programs: Vec<Value>,
        globals: Value,
        timeout_ms: f64,
    ) -> Vec<filters::FilterResult> {
        let handles: Vec<u32> = programs.into_iter().map(register_program).collect();
        let options = ExecuteFiltersOptions {
            timeout_ms: Some(timeout_ms),
            budget_ms: None,
        };
        let results = run_registered_filters(handles.clone(), Some(options), || Ok(globals), || {})
            .expect("no panic");
        handles.into_iter().for_each(release_program);
        results
    }

    fn name_equals(value: &str) -> Value {
        json!(["_H", 1, 32, value, 32, "name", 1, 1, 11, 38])
    }

    #[test]
    fn execute_filters_returns_one_result_per_handle_in_order() {
        let _guard = registry_guard();
        let one = register_program(program(1));
        let released = register_program(program(2));
        let three = register_program(json!(["_H", 1, 32, "abc", 38]));
        release_program(released);

        let results =
            run_registered_filters(vec![three, released, one], None, || Ok(json!({})), || {})
                .expect("no panic");

        assert_eq!(results[0].result_type.as_deref(), Some("String(3)"));
        assert!(results[1]
            .error
            .as_deref()
            .unwrap()
            .contains("unknown program handle"));
        assert_eq!(results[2].result_type.as_deref(), Some("Number"));
        release_program(one);
        release_program(three);
    }

    #[test]
    fn a_filter_matches_only_when_it_returns_true_and_its_value_stays_in_rust() {
        let _guard = registry_guard();
        let results = run_filters(
            vec![
                name_equals("a"),
                json!(["not bytecode"]),
                name_equals("b"),
                json!(["_H", 1, 32, "name", 1, 1, 38]),
            ],
            json!({ "name": "abc" }),
            filters::DEFAULT_FILTER_TIMEOUT_MS,
        );

        assert!(!results[0].matched);
        assert!(results[1]
            .error
            .as_deref()
            .unwrap()
            .starts_with("invalid program"));
        assert!(!results[2].matched);
        assert!(!results[3].matched);
        assert_eq!(results[3].result_type.as_deref(), Some("String(3)"));

        let matching = run_filters(
            vec![name_equals("a")],
            json!({ "name": "a" }),
            filters::DEFAULT_FILTER_TIMEOUT_MS,
        );
        assert!(matching[0].matched);
    }

    #[test]
    fn a_program_past_its_deadline_errors_and_the_next_program_still_runs() {
        let _guard = registry_guard();
        let forever = json!(["_H", 1, 39, -2]);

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
        assert!(results[1].matched);
    }

    #[test]
    fn filters_past_the_event_budget_stop_and_the_rest_do_not_run() {
        let _guard = registry_guard();
        let forever = register_program(json!(["_H", 1, 39, -2]));
        let next = register_program(program(1));
        let options = ExecuteFiltersOptions {
            timeout_ms: Some(10_000.0),
            budget_ms: Some(20.0),
        };

        let results =
            run_registered_filters(vec![forever, next], Some(options), || Ok(json!({})), || {})
                .expect("no panic");

        let errors: Vec<&str> = results
            .iter()
            .map(|r| r.error.as_deref().unwrap_or_default())
            .collect();
        assert_eq!(
            errors,
            vec![
                "Event budget of 20 ms exceeded",
                "Event budget of 20 ms spent"
            ]
        );
        release_program(forever);
        release_program(next);
    }

    #[test]
    fn an_event_budget_that_is_not_a_finite_duration_is_refused() {
        for budget_ms in [f64::INFINITY, f64::NAN, -1.0] {
            let options = ExecuteFiltersOptions {
                timeout_ms: None,
                budget_ms: Some(budget_ms),
            };

            assert!(
                run_registered_filters(vec![], Some(options), || Ok(json!({})), || {}).is_err()
            );
        }
    }

    #[test]
    fn converting_the_globals_counts_against_the_event_budget() {
        let _guard = registry_guard();
        let one = register_program(program(1));
        let options = ExecuteFiltersOptions {
            timeout_ms: None,
            budget_ms: Some(1.0),
        };

        let results = run_registered_filters(
            vec![one],
            Some(options),
            || {
                std::thread::sleep(std::time::Duration::from_millis(5));
                Ok(json!({}))
            },
            || {},
        )
        .expect("no panic");

        let unconvertible =
            run_registered_filters(vec![one], None, || panic!("todo: BigInt"), || {});
        assert!(
            unconvertible.is_err(),
            "a conversion panic is an error, not an abort"
        );

        let discarded = std::cell::Cell::new(false);
        let failed_after_the_budget = run_registered_filters(
            vec![one],
            Some(ExecuteFiltersOptions {
                timeout_ms: None,
                budget_ms: Some(1.0),
            }),
            || {
                std::thread::sleep(std::time::Duration::from_millis(5));
                Err(napi::Error::from_reason("unconvertible"))
            },
            || discarded.set(true),
        )
        .expect("a spent budget, not the conversion error");
        assert!(
            discarded.get(),
            "the pending conversion error was left for Node to throw"
        );

        for result in [&results[0], &failed_after_the_budget[0]] {
            assert_eq!(result.error.as_deref(), Some("Event budget of 1 ms spent"));
        }
        release_program(one);
    }

    #[test]
    fn a_program_that_finishes_or_fails_past_its_deadline_is_a_timeout() {
        let _guard = registry_guard();
        let equals_on_an_empty_stack = json!(["_H", 1, 11]);

        let results = run_filters(vec![program(1), equals_on_an_empty_stack], json!({}), 0.0);

        for result in results {
            let error = result.error.as_deref().unwrap();
            assert!(error.starts_with("Execution timed out"), "{error}");
        }
    }

    #[test]
    fn strings_on_the_stack_count_against_the_memory_limit() {
        let _guard = registry_guard();
        // loop { push globals.big }: every copy sits on the stack, none on the heap.
        let pushing = json!(["_H", 1, 32, "big", 1, 1, 39, -6]);
        let big = "x".repeat(1024 * 1024);

        let results = run_filters(vec![pushing], json!({ "big": big }), 60_000.0);

        let error = results[0].error.as_deref().unwrap();
        assert!(error.starts_with("Memory limit of"), "{error}");
    }

    #[test]
    fn print_returns_null_and_the_filter_continues() {
        let _guard = registry_guard();
        let printing = json!(["_H", 1, 31, 32, "hello", 2, "print", 1, 11, 38]);

        let results = run_filters(
            vec![printing],
            json!({}),
            filters::DEFAULT_FILTER_TIMEOUT_MS,
        );

        assert_eq!(results[0].error, None);
        assert!(results[0].matched);
    }

    fn trace(program: Value, globals: Value, timeout_ms: f64) -> filters::FilterTrace {
        let handle = register_program(program);
        let options = TraceFilterOptions {
            timeout_ms: Some(timeout_ms),
        };
        let trace = run_trace_filter(handle, Some(options), || Ok(globals)).expect("no panic");
        release_program(handle);
        trace
    }

    #[test]
    fn a_trace_holds_each_instruction_with_value_types_but_no_values() {
        let _guard = registry_guard();
        let trace = trace(
            name_equals("a"),
            json!({ "name": "secret" }),
            filters::DEFAULT_FILTER_TIMEOUT_MS,
        );

        let steps: Vec<(u32, &str, Option<&str>)> = trace
            .steps
            .iter()
            .map(|s| (s.ip, s.op.as_str(), s.produced.as_deref()))
            .collect();
        assert_eq!(
            steps,
            vec![
                (2, "32/STRING", Some("String(1)")),
                (4, "32/STRING", Some("String(4)")),
                (6, "1/GET_GLOBAL", Some("String(6)")),
                (8, "11/EQ", Some("Boolean")),
                (9, "38/RETURN", None),
            ]
        );
        assert_eq!(trace.stop, "finished");
    }

    #[test]
    fn a_failing_native_call_is_the_last_step_and_keeps_its_operand_types() {
        let _guard = registry_guard();
        let parsing = json!(["_H", 1, 31, 2, "jsonParse", 1, 38]);

        let trace = trace(parsing, json!({}), filters::DEFAULT_FILTER_TIMEOUT_MS);

        let last = trace.steps.last().unwrap();
        assert_eq!((last.ip, last.op.as_str()), (3, "2/CALL_GLOBAL"));
        assert_eq!(last.operands, vec!["Null"]);
        assert_eq!(trace.stop, "error");
    }

    #[test]
    fn a_trace_cut_short_says_whether_the_clock_or_the_step_cap_stopped_it() {
        let _guard = registry_guard();
        let forever = json!(["_H", 1, 39, -2]);

        let timed_out = trace(program(1), json!({}), 0.0);
        let capped = trace(forever, json!({}), 60_000.0);
        let handle = register_program(program(1));
        let converted_past_the_deadline = run_trace_filter(
            handle,
            Some(TraceFilterOptions {
                timeout_ms: Some(1.0),
            }),
            || {
                std::thread::sleep(std::time::Duration::from_millis(5));
                Ok(json!({}))
            },
        )
        .expect("no panic");
        let unconvertible = run_trace_filter(handle, None, || panic!("todo: BigInt"));
        release_program(handle);

        assert!(
            unconvertible.is_err(),
            "a conversion panic is an error, not an abort"
        );
        assert_eq!(timed_out.stop, "timeout");
        assert_eq!(capped.stop, "trace_limit");
        assert_eq!(capped.steps.len(), filters::MAX_TRACED_STEPS);
        assert_eq!(converted_past_the_deadline.stop, "timeout");
        assert!(converted_past_the_deadline.steps.is_empty());
    }

    #[test]
    fn released_handles_are_reused_so_the_registry_stays_bounded() {
        let _guard = registry_guard();
        let first = register_program(program(1));
        release_program(first);
        let second = register_program(program(2));
        assert_eq!(first, second);

        let result = execute_registered_sync(second, json!({}), None).expect("no panic");
        assert_eq!(result.error, None);
        assert_eq!(result.result, Some(json!(2)));
    }

    #[test]
    fn executing_a_released_handle_errors_instead_of_running_a_stale_program() {
        let _guard = registry_guard();
        let handle = register_program(program(1));
        release_program(handle);

        let result = execute_registered_sync(handle, json!({}), None).expect("no panic");
        assert!(result.result.is_none());
        assert!(result
            .error
            .as_deref()
            .unwrap()
            .contains("unknown program handle"));
    }

    #[test]
    fn releasing_twice_does_not_hand_the_same_slot_out_to_two_registrations() {
        let _guard = registry_guard();
        let handle = register_program(program(1));
        release_program(handle);
        release_program(handle);

        let a = register_program(program(1));
        let b = register_program(program(2));
        assert_ne!(a, b);

        assert_eq!(
            execute_registered_sync(a, json!({}), None)
                .expect("no panic")
                .result,
            Some(json!(1))
        );
        assert_eq!(
            execute_registered_sync(b, json!({}), None)
                .expect("no panic")
                .result,
            Some(json!(2))
        );
    }
}

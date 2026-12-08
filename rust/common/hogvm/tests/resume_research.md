# CDP HogVM resume compatibility

The Rust crate can resume ordinary CDP handler results. The two VMs cannot yet exchange every continuation with the same behavior.
This assessment uses the code at [a59afd57b0a1](https://github.com/PostHog/posthog/commit/a59afd57b0a179a387b7ac074ea93e8f0b0d2365).

## Handler returns

I counted 19 active registrations, including `fetch`. The registry imports [these handlers](../../../../nodejs/src/cdp/async-functions/index.ts). The [return-value example](../../../../nodejs/src/cdp/async-functions/example.ts#L12-L24) is unregistered, and its ticket-handler routing is out of date.

The “yes” column concerns the representative values in the [cross-VM suite](resume_research.cjs), using the current snapshot layout and direct global calls. Each test resumes both ways over JSON. It uses a synthetic response and exercises the adapter that removes the already-pushed result from a ready Node snapshot before calling Rust's `resume`. It does not exercise the handler's side effect.

| Handler | Return delivered to Hog | Resumes on Rust? |
| --- | --- | --- |
| [`fetch`](../../../../nodejs/src/cdp/async-functions/fetch-handler.ts) | Queued HTTP result, `{status, body?}` | Yes, JSON object |
| [`postHogAddToStaticCohort`](../../../../nodejs/src/cdp/async-functions/add-to-static-cohort.ts) | Inline HTTP result, `{status, body?}` | Yes, JSON object |
| [`postHogClassify`](../../../../nodejs/src/cdp/async-functions/classify.ts) | Inline HTTP result, `{status, body?}` | Yes, JSON object |
| [`postHogCreateAccount`](../../../../nodejs/src/cdp/async-functions/customer_analytics.ts#L216) | Inline HTTP result, `{status, body?}` | Yes, JSON object |
| [`postHogCreateCustomerTask`](../../../../nodejs/src/cdp/async-functions/create-customer-task.ts) | Inline HTTP result, `{status, body?}` | Yes, JSON object |
| [`postHogCreateTask`](../../../../nodejs/src/cdp/async-functions/create-task.ts) | Queued HTTP result, `{status, body?}` | Yes, JSON object |
| [`postHogGetAccount`](../../../../nodejs/src/cdp/async-functions/customer_analytics.ts#L87) | Inline HTTP result, `{status, body?}` | Yes, JSON object |
| [`postHogGetTicket`](../../../../nodejs/src/cdp/async-functions/conversations.ts#L65) | Inline HTTP result, `{status, body?}` | Yes, JSON object |
| [`postHogOptOutOfMessages`](../../../../nodejs/src/cdp/async-functions/opt-out-of-messages.ts) | Inline HTTP result, `{status, body?}` | Yes, JSON object |
| [`postHogReplayVisionScan`](../../../../nodejs/src/cdp/async-functions/replay-vision-scan.ts) | Queued HTTP result, `{status, body?}` | Yes, JSON object |
| [`postHogRunScout`](../../../../nodejs/src/cdp/async-functions/run-scout.ts) | Queued HTTP result, `{status, body?}` | Yes, JSON object |
| [`postHogSendTicketMessage`](../../../../nodejs/src/cdp/async-functions/conversations.ts#L173) | Inline HTTP result, `{status, body?}` | Yes, JSON object |
| [`postHogSetAccountProperties`](../../../../nodejs/src/cdp/async-functions/customer_analytics.ts#L177) | Inline HTTP result, `{status, body?}` | Yes, JSON object |
| [`postHogSlackDmTeamMember`](../../../../nodejs/src/cdp/async-functions/slack-dm-team-member.ts) | Inline HTTP result, `{status, body?}` | Yes, JSON object |
| [`postHogUpdateAccount`](../../../../nodejs/src/cdp/async-functions/customer_analytics.ts#L139) | Inline HTTP result, `{status, body?}` | Yes, JSON object |
| [`postHogUpdateTicket`](../../../../nodejs/src/cdp/async-functions/conversations.ts#L129) | Inline HTTP result, `{status, body?}` | Yes, JSON object |
| [`sendEmail`](../../../../nodejs/src/cdp/services/messaging/email.service.ts#L1002) | `{success: boolean}` on the paths that return to Hog | Yes, JSON boolean field |
| [`sendPushNotification`](../../../../nodejs/src/cdp/services/messaging/push-notification.service.ts#L521) | `{success: boolean, error: string \| null}`. The workflow template can finish at the send. | Yes, JSON boolean and nullable string |
| [`produceToWarehouseWebhooks`](../../../../nodejs/src/cdp/async-functions/warehouse-webhooks.ts#L37) | `null` | Yes, JSON null |

The [inline helper](../../../../nodejs/src/cdp/async-functions/internal-api-call.ts#L70-L176) and [fetch worker](../../../../nodejs/src/cdp/services/hog-executor-async.service.ts#L625-L667) set the HTTP body from parsed JSON, text, or `undefined` where applicable. The fetch worker also coalesces a parsed null body to its fallback. JSON omits an `undefined` member. A direct body read then yields null in both VMs, but Node's in-memory `keys()` can see the member before serialization. Rust's current resume path also sorts object keys in the tested build, which changes Hog's `keys()` output for an ordinary HTTP response. Preserve ordered values and the inline absent-value distinction where observable. Retries and terminal failures that stop execution owe no return to the suspended VM.

## Stored continuations

A [destination](../../../../nodejs/src/cdp/services/hog-executor.service.ts#L343-L394) holds `state.vmState`. A [workflow step](../../../../nodejs/src/cdp/services/hogflows/actions/hog_function.ts#L331-L355) saves that state under `state.currentAction.hogFunctionState` with queue routing fields alongside it. [The workflow executor](../../../../nodejs/src/cdp/services/hogflows/hogflow-functions.service.ts#L146-L155) reuses the saved inputs and state. [Kafka](../../../../nodejs/src/cdp/services/job-queue/job-queue-kafka.ts#L105-L145) serializes the invocation as JSON, optionally compresses it, and [parses and migrates it](../../../../nodejs/src/cdp/services/job-queue/job-queue-kafka.ts#L208-L261) on read. [Cyclotron's Postgres codec](../../../../nodejs/src/cdp/services/cyclotron-v2/job-codec.ts) serializes the state and queue fields to JSON bytes in [`cyclotron_jobs.state`](../../../../nodejs/src/cdp/services/cyclotron-v2/README.md#schema). When sealing applies, those same VM fields round-trip inside the sealed job data.

Node materializes a completed handler result on the saved stack. Rust's [`resume`](../src/vm.rs#L1754-L1767) restores a pre-result snapshot and pushes a separate value. The adapter needs to know whether the job still owes the handler operation or already has its result. For a legacy ready state, take the recorded final stack value and pass it once. Retries and queue handoffs must preserve this distinction.

| Snapshot case | Evidence and verdict |
| --- | --- |
| Root bytecode, nested closures, open and closed upvalues, active catch | Both directions returned 42 after two suspensions and a handled throw. The [existing Rust suite](async_resume.rs#L247-L268) also resumes a frozen Node open-upvalue snapshot. |
| Built-in STL frames | An `arrayMap` callback suspended and returned through the STL frame in both directions. Node can also load custom chunks, while Rust [resolves chunks from its context](../src/vm.rs#L1627-L1679). The CDP executor supplies globals and host functions. It does not configure custom module loading. |
| Legacy forms | Node [reads a root-only `bytecode` field](../../../../common/hogvm/typescript/src/execute.ts#L203-L226). That envelope is rejected by Rust's `VmSnapshot` decoder. Rust also lacks [legacy `DECLARE_FN` dispatch](../src/vm.rs#L305-L319) and the [`_h` marker](../src/program.rs#L90-L111). The types give no evidence about how many legacy jobs are still queued. |
| Tuple locals | Node emits an array after serialization, losing the tuple flag. Rust emits a tagged tuple that Node reads as an object. A converter needs a stated compatibility rule for old arrays, whose wire representation no longer distinguishes a tuple. |
| Counters and tracing | At the second suspension both VMs incremented `asyncSteps` and `ops` and retained at least the incoming `maxMemUsed`. Peak estimates use runtime-specific accounting. Node accumulates `syncDuration` and starts a new trace segment at each resume. Rust writes zero duration, carries the trace prefix, and returns only the value at completion. The binding needs completion and error stats for the [existing CDP logs](../../../../nodejs/src/cdp/services/hog-executor.service.ts#L391-L404). |

## Proposed addon API

The [addon](../node/src/lib.rs) currently exports init, single and batch sync execution, and the registered-program variants. Add two entry points for the queue executor. This is a proposed contract.

```ts
type HogProgram = { bytecode: unknown[]; version: string }
type HogOptions = {
    globals: HogValue
    asyncFunctions: readonly string[]
    maxOps: number
    maxAsyncSteps: number
    maxMemoryBytes: number
    timeoutMs: number
}
type HogHost = {
    postHogCapture(event: HogValue): HogValue
    generateMessagingPreferencesUrl(identifier: HogValue): string | null
}
type HogStep = {
    stats: { ops: number; asyncSteps: number; maxMemUsed: number; syncDurationMs: number }
    logs: string[]
    logsTruncated: boolean
} & (
    | { status: 'finished'; value: HogValue }
    | { status: 'suspended'; request: { id: string; name: string; args: HogValue[] }; continuation: Buffer }
    | { status: 'failed'; error: { kind: string; message: string } }
)

declare function executeResumable(program: HogProgram, options: HogOptions, host: HogHost): HogStep
declare function resume(
    program: HogProgram,
    continuation: Buffer,
    completion: { requestId: string; value: HogValue },
    options: HogOptions,
    host: HogHost
): HogStep
```

`HogValue` is a data-only wire type with explicit representations for order and non-JSON Hog values. The queue owner stores a versioned continuation, the pending request identity, and completion separately. A legacy adapter reads trusted Node jobs. Enable new writes after all readers support the format. Prove rolling handoffs and rollback on fixtures before enabling them.

Keep `print` in Rust using the [existing buffered logging pattern](../node/src/ext_fns.rs#L44-L71), with CDP's sanitization and limits at the edge. For `postHogCapture`, keep invocation policy and event buffering in the [Node host](../../../../nodejs/src/cdp/services/hog-executor.service.ts#L293-L339). Keep `generateMessagingPreferencesUrl` in the [Node token service](../../../../nodejs/src/cdp/services/hog-executor-async.service.ts#L255-L264). Use explicit synchronous, data-only host callbacks for those two calls on the Node thread so they keep their return, error, and ordering semantics. An async worker-thread binding would need separate host-request handling. The Rust transformation stubs serve a different caller today.

Accept resume state only from the trusted job store. Bind the continuation to its invocation, program version, and pending request. Verify the version, permitted chunks, instruction and stack bounds, frame and catch consistency, and upvalue references before restoring. Apply size, depth, stack, heap, cumulative step and async budgets, and an execution deadline on every path. Report invalid or unsupported state as a failed invocation without replaying its program. Keep handler replies on the data path and host capabilities in an explicit allowlist.

## Reproduce the checks

Run from the repository root with the worktree's Flox environment.

```sh
.codex/with-flox cargo test --locked --manifest-path rust/Cargo.toml -p hogvm --test async_resume
.codex/with-flox cargo build --locked --manifest-path rust/Cargo.toml -p hogvm --example resume_research
.codex/with-flox pnpm --dir common/hogvm/typescript exec node --test ../../../rust/common/hogvm/tests/resume_research.cjs
```

The [driver](../examples/resume_research.rs) uses the production crate API. The [bytecode fixtures](static/resume_research_programs.json) were compiled with HogQL's `create_bytecode`, with `asyncFetch` declared as a supported host function. The tests use the TypeScript VM source directly, with no addon or queue service required.

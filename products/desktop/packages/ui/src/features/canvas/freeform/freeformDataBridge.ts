import { callCanvasConnector } from "@posthog/core/canvas/callCanvasConnector";
import type { CanvasConnectorPermission } from "@posthog/core/canvas/canvasConnectorPermissionService";
import type {
  CanvasCaptureInput,
  CanvasConnectorCallInput,
  CanvasDataQueryInput,
  CanvasLoadInsightInput,
} from "@posthog/core/canvas/freeformSchemas";
import { canvasConnectorCallInput } from "@posthog/core/canvas/freeformSchemas";
import {
  invokeCanvasAction,
  invokeCanvasTool,
} from "@posthog/core/canvas/invokeCanvasAction";
import type { QueryClient } from "@tanstack/react-query";
import { hostClient } from "../hostClient";

// Capability gating (assertCanvasCapability) lives in
// @posthog/core/canvas/canvasCapabilities — it's a pure business rule, not a
// transport concern; this file owns only the request routing + read cache.

// Namespace for every cached canvas read.
export const CANVAS_QUERY_KEY = "canvasData/read";

const TOOL_REGISTRY_STALE_MS = 5 * 60 * 1_000;

// Deterministic stringify for cache keys: object keys are emitted in sorted order
// at every depth so two reads that differ only by key order share a cache entry.
// `undefined` and non-finite numbers get distinct tokens — JSON.stringify would
// collapse them all to `null`, so `[undefined]` and `[null]` would wrongly share a
// cache entry (and thus a result).
function stableStringify(value: unknown): string {
  if (value === undefined) return "undef";
  if (value === null) return "null";
  if (typeof value === "number") {
    return Number.isFinite(value) ? String(value) : `num:${String(value)}`;
  }
  if (typeof value !== "object") return JSON.stringify(value);
  if (Array.isArray(value)) {
    // Positional: keep `undefined` holes distinct from `null`.
    return `[${value.map(stableStringify).join(",")}]`;
  }
  // Object: an absent key and an explicit `undefined` value serialize the same
  // over tRPC, so dropping undefined-valued keys keeps the key in sync with what
  // the server actually receives.
  const entries = Object.entries(value as Record<string, unknown>)
    .filter(([, v]) => v !== undefined)
    .sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0))
    .map(([k, v]) => `${JSON.stringify(k)}:${stableStringify(v)}`);
  return `{${entries.join(",")}}`;
}

// How long a STALE host result (served cache-first while the server recomputes
// in the background) stays in the client cache before the next canvas read
// re-asks the host: long enough to absorb render-loop reads, short enough
// that the recomputed numbers arrive promptly.
const STALE_RESULT_RETRY_SECONDS = 15;

// Reads go through the shared QueryClient cache: an iframe re-boot, a canvas
// code-swap, and live edit re-renders all resolve a repeated read from cache
// instead of re-hitting ClickHouse, and concurrent identical reads dedupe. The key
// is content-based (no canvas id) so identical reads across canvases — and across a
// card preview and its full view — share one entry.
function cachedRead<T>(
  queryClient: QueryClient,
  method: string,
  input: unknown,
  run: (signal: AbortSignal) => Promise<T>,
  refreshSeconds?: number,
) {
  const queryKey = [CANVAS_QUERY_KEY, method, stableStringify(input)] as const;
  // A stale entry (host said the server cache was older than the canvas's
  // refresh window) is retried on a short leash instead of sitting for the
  // whole window; the background recompute it triggered lands in between.
  const cached = queryClient.getQueryData<{ stale?: boolean }>(queryKey);
  const lifetimeSeconds = cached?.stale
    ? STALE_RESULT_RETRY_SECONDS
    : (refreshSeconds ?? 5 * 60);
  return queryClient.fetchQuery({
    queryKey,
    queryFn: ({ signal }) => run(signal),
    ...(method === "connectorCall" ? { retry: false } : {}),
    meta: method === "connectorCall" ? { authScoped: true } : undefined,
    staleTime: lifetimeSeconds * 1_000,
    // At least the refresh interval, or GC would evict an inactive entry
    // before it goes stale and force an early backend re-read.
    gcTime: Math.max(refreshSeconds ?? 5 * 60, 10 * 60) * 1_000,
  });
}

// Connector results describe live external state (open pull requests, today's
// meetings), so they go stale faster than a saved insight.
const CONNECTOR_DEFAULT_REFRESH_SECONDS = 60;

async function requireConnectorConsent(
  queryClient: QueryClient,
  dashboardId: string,
  sourceVersionId: string,
  input: CanvasConnectorCallInput,
  requestPermission: (
    input: CanvasConnectorPermission,
    signal?: AbortSignal,
  ) => Promise<boolean>,
): Promise<void> {
  const queryKey = [
    "canvasData/connectorConsent",
    dashboardId,
    sourceVersionId,
    input.provider,
    input.tool,
  ] as const;
  if (
    queryClient.getQueryData(queryKey) === false &&
    navigator.userActivation?.isActive === true
  ) {
    queryClient.removeQueries({ queryKey, exact: true });
  }
  const allowed = await queryClient.fetchQuery({
    queryKey,
    queryFn: ({ signal }) =>
      requestPermission({ ...input, reason: "canvas" }, signal),
    retry: false,
    staleTime: Infinity,
    gcTime: 10 * 60 * 1_000,
    meta: { authScoped: true },
  });
  if (!allowed) {
    throw new Error(
      "Connector access was not granted. Click in the canvas to try again.",
    );
  }
}

function refreshSeconds(value: unknown): number | undefined {
  if (value === undefined) return undefined;
  if (
    !Number.isInteger(value) ||
    (value as number) < 30 ||
    (value as number) > 86_400
  ) {
    throw new Error("refresh must be an integer between 30 and 86400 seconds");
  }
  return value as number;
}

// Resolves a `ph.*` data-request from a freeform canvas (edit mode). The host
// injects the PostHog token; the iframe only ever sees the result. The QueryClient
// is passed in by the calling component (via useQueryClient) rather than resolved
// here, so this stays a pure function with no host/DI coupling. View/published mode
// (Phase 3) swaps this for a share-token proxy that accepts only `run` of an
// allowlisted named insight.
export async function handleFreeformDataRequest(
  method: string,
  payload: unknown,
  queryClient: QueryClient,
  // State and actions are canvas-scoped, unlike the content-keyed reads above,
  // so the caller passes the canvas identity in.
  context?: {
    dashboardId?: string;
    sourceVersionId?: string;
    requestConnectorPermission?: (
      input: CanvasConnectorPermission,
      signal?: AbortSignal,
    ) => Promise<boolean>;
  },
): Promise<unknown> {
  const requireDashboardId = (): string => {
    if (!context?.dashboardId) {
      throw new Error(`${method} requires a canvas context`);
    }
    return context.dashboardId;
  };
  switch (method) {
    case "query": {
      const input = payload as CanvasDataQueryInput;
      const hasQuery = input?.query != null && typeof input.query === "object";
      const hasHogql =
        typeof input?.hogql === "string" && input.hogql.length > 0;
      if (!hasQuery && !hasHogql) {
        throw new Error(
          "ph.query requires a typed query node or a HogQL string",
        );
      }
      const refresh = refreshSeconds(input.refresh);
      // `refresh` stays out of the cache key (same data, different lifetime)
      // but rides the host call: it is the staleness window the host serves
      // cache-first against.
      const args = {
        query: input.query,
        hogql: input.hogql,
        params: input.params,
      };
      const result = await cachedRead(
        queryClient,
        "query",
        // Each canvas version gets its own read check, so it must not be
        // served a result another canvas or version was checked for.
        {
          ...args,
          canvas: context?.dashboardId,
          version: context?.sourceVersionId,
        },
        async () => {
          if (context?.dashboardId) {
            await hostClient().dashboards.checkReadAccess.mutate({
              id: context.dashboardId,
              sourceVersionId: context.sourceVersionId,
              query: input.query ?? { kind: "HogQLQuery", query: input.hogql },
            });
          }
          return hostClient().canvasData.query.mutate({ ...args, refresh });
        },
        refresh,
      );
      // The stale marker is bridge-internal cache policy, not canvas data.
      if (result && typeof result === "object" && "stale" in result) {
        const { stale: _stale, ...clean } = result;
        return clean;
      }
      return result;
    }
    case "loadInsight": {
      const input = payload as CanvasLoadInsightInput;
      if (!input?.shortId || typeof input.shortId !== "string") {
        throw new Error("ph.loadInsight(shortId) requires an insight short id");
      }
      // `variables` is part of the cache key, not just the request: the same insight
      // loaded for two different products is two different results, and omitting it
      // here would serve the first product's numbers for every one of them.
      const args = {
        shortId: input.shortId,
        dateRange: input.dateRange,
        variables: input.variables,
      };
      return cachedRead(
        queryClient,
        "loadInsight",
        {
          ...args,
          canvas: context?.dashboardId,
          version: context?.sourceVersionId,
        },
        async () => {
          if (context?.dashboardId) {
            await hostClient().dashboards.checkReadAccess.mutate({
              id: context.dashboardId,
              sourceVersionId: context.sourceVersionId,
              insightShortId: input.shortId,
            });
          }
          return hostClient().canvasData.loadInsight.mutate(args);
        },
        refreshSeconds(input.refresh),
      );
    }
    case "capture": {
      const input = payload as CanvasCaptureInput;
      if (!input?.event || typeof input.event !== "string") {
        throw new Error("ph.capture(event) requires an event name");
      }
      // A side-effect, never cached.
      return hostClient().canvasData.capture.mutate({
        event: input.event,
        distinctId: input.distinctId,
        properties: input.properties,
      });
    }
    case "stateGet": {
      const input = payload as { key?: string; scope?: "user" | "shared" };
      if (!input?.key || typeof input.key !== "string") {
        throw new Error("ph.state.get(key) requires a key");
      }
      // Never cached: state is the canvas's live memory, and a stale read
      // would undo the write the canvas just made.
      const entries = await hostClient().dashboards.listState.query({
        id: requireDashboardId(),
        scope: input.scope ?? "user",
      });
      return entries.find((entry) => entry.key === input.key)?.value ?? null;
    }
    case "stateSet": {
      const input = payload as {
        key?: string;
        value?: unknown;
        scope?: "user" | "shared";
      };
      if (!input?.key || typeof input.key !== "string") {
        throw new Error("ph.state.set(key, value) requires a key");
      }
      await hostClient().dashboards.setState.mutate({
        id: requireDashboardId(),
        scope: input.scope ?? "user",
        key: input.key,
        value: input.value ?? null,
      });
      return { ok: true };
    }
    case "stateList": {
      const input = payload as { scope?: "user" | "shared" };
      return hostClient().dashboards.listState.query({
        id: requireDashboardId(),
        scope: input?.scope,
      });
    }
    case "actionInvoke": {
      const input = payload as {
        verb?: string;
        payload?: Record<string, unknown>;
      };
      if (!input?.verb || typeof input.verb !== "string") {
        throw new Error("ph.actions.invoke(verb, payload) requires a verb");
      }
      // A write into PostHog, never cached.
      const client = hostClient().dashboards;
      return invokeCanvasAction(
        {
          id: requireDashboardId(),
          verb: input.verb,
          payload: input.payload ?? {},
        },
        () => client.listActions.query(),
        (action) => window.confirm(`${action.summary}\n\nContinue?`),
        (action) => client.invokeAction.mutate(action),
      );
    }
    case "toolRead":
    case "toolCall": {
      const input = payload as {
        tool?: string;
        arguments?: Record<string, unknown>;
      };
      if (!input?.tool || typeof input.tool !== "string") {
        throw new Error("ph.tools requires a tool name");
      }
      // Reads and writes into PostHog as the viewer, never cached.
      const client = hostClient().dashboards;
      const { result } = await invokeCanvasTool(
        {
          id: requireDashboardId(),
          tool: input.tool,
          arguments: input.arguments ?? {},
        },
        method === "toolCall",
        // Cached so a board that reads many flags fetches the registry once. A desktop session
        // outlives backend deploys, so the cache expires: `read_only` decides which tools skip
        // the click and the confirm.
        () =>
          queryClient.fetchQuery({
            queryKey: [CANVAS_QUERY_KEY, "tools"],
            queryFn: () => client.listTools.query(),
            staleTime: TOOL_REGISTRY_STALE_MS,
          }),
        (tool, args) =>
          window.confirm(
            `${tool.summary}\n\n${tool.name}\n${JSON.stringify(args, null, 2)}\n\nContinue?`,
          ),
        (call) => client.invokeTool.mutate(call),
      );
      return result;
    }
    case "connectorCall": {
      const dashboardId = requireDashboardId();
      const input = canvasConnectorCallInput.parse(payload);
      if (!context?.sourceVersionId) {
        throw new Error("Connector calls require a saved canvas version");
      }
      const requestPermission = context.requestConnectorPermission;
      if (!requestPermission)
        throw new Error("Connector permission dialog is not available");
      await requireConnectorConsent(
        queryClient,
        dashboardId,
        context.sourceVersionId,
        input,
        requestPermission,
      );
      // Keyed by canvas as well as content: the capability check that admitted
      // the call is per canvas, so a result must not leak into a canvas that
      // did not declare the tool.
      const args = {
        id: requireDashboardId(),
        provider: input.provider,
        tool: input.tool,
        arguments: input.arguments ?? {},
      };
      return cachedRead(
        queryClient,
        "connectorCall",
        { ...args, sourceVersionId: context.sourceVersionId },
        (signal) =>
          callCanvasConnector(
            input,
            (approvalToken, signal) =>
              hostClient().dashboards.callConnector.mutate(
                {
                  ...args,
                  ...(approvalToken ? { approval_token: approvalToken } : {}),
                },
                { signal },
              ),
            requestPermission,
            signal,
          ),
        refreshSeconds(input.refresh) ?? CONNECTOR_DEFAULT_REFRESH_SECONDS,
      );
    }
    case "run":
      // Named, server-stored insights land in Phase 3 (the live published tier).
      throw new Error("ph.run is not available yet (named queries: Phase 3)");
    default:
      throw new Error(`Unknown data method "${method}"`);
  }
}

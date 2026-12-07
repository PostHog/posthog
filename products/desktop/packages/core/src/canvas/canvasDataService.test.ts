import type { RootLogger } from "@posthog/di/logger";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { CanvasDataService } from "./canvasDataService";
import type { InsightFetchResult } from "./posthogApi";

// loadInsight reads a saved insight's stored result via posthogApi; stub the
// module so the service never reaches the network.
const fetchInsightByShortId = vi.fn();
const runQuery = vi.fn();
const readCachedQuery = vi.fn();
vi.mock("./posthogApi", () => ({
  fetchInsightByShortId: (...args: unknown[]) => fetchInsightByShortId(...args),
  runQuery: (...args: unknown[]) => runQuery(...args),
  readCachedQuery: (...args: unknown[]) => readCachedQuery(...args),
  fetchCurrentUser: vi.fn(),
}));

// A logger whose .scope() yields a no-op warn (the only method the service uses).
const fakeLogger = {
  scope: () => ({ warn: vi.fn() }),
} as unknown as RootLogger;

function makeService() {
  return new CanvasDataService({} as never, fakeLogger);
}

function insight(partial: Partial<InsightFetchResult>): InsightFetchResult {
  return {
    shortId: "abc123",
    name: null,
    sourceKind: "TrendsQuery",
    display: null,
    queryKind: "TrendsQuery",
    columns: [],
    results: [],
    resolvedVariables: {},
    ...partial,
  };
}

describe("CanvasDataService.query cache-first", () => {
  beforeEach(() => {
    runQuery.mockReset();
    readCachedQuery.mockReset();
  });

  const node = { kind: "TrendsQuery" };

  it("serves a cached result inside the declared window without computing", async () => {
    readCachedQuery.mockResolvedValue({
      columns: [],
      results: [{ count: 5 }],
      lastRefresh: new Date().toISOString(),
    });

    const result = await makeService().query({ query: node, refresh: 60 });

    expect(result.results).toEqual([{ count: 5 }]);
    expect(result.stale).toBeUndefined();
    expect(runQuery).not.toHaveBeenCalled();
  });

  it("serves a stale cached result immediately and recomputes in the background once", async () => {
    readCachedQuery.mockResolvedValue({
      columns: [],
      results: [{ count: 5 }],
      lastRefresh: new Date(Date.now() - 10 * 60_000).toISOString(),
    });
    runQuery.mockResolvedValue({ columns: [], results: [], lastRefresh: null });
    const service = makeService();

    const first = await service.query({ query: node, refresh: 60 });
    const second = await service.query({ query: node, refresh: 60 });

    expect(first.stale).toBe(true);
    expect(second.stale).toBe(true);
    // The background recompute is rate-limited per query, so back-to-back
    // stale reads must not stack ClickHouse runs.
    expect(runQuery).toHaveBeenCalledTimes(1);
    expect(runQuery).toHaveBeenCalledWith(expect.anything(), node, {
      refresh: "force_async",
    });
  });

  it("computes blocking on a cache miss", async () => {
    readCachedQuery.mockResolvedValue(null);
    runQuery.mockResolvedValue({
      columns: [],
      results: [{ count: 9 }],
      lastRefresh: null,
    });

    const result = await makeService().query({ query: node, refresh: 60 });

    expect(result.results).toEqual([{ count: 9 }]);
    expect(runQuery).toHaveBeenCalledWith(expect.anything(), node, {
      refresh: "blocking",
    });
  });

  it("keeps one-shot semantics when no refresh window is declared", async () => {
    runQuery.mockResolvedValue({
      columns: [],
      results: [{ count: 1 }],
      lastRefresh: null,
    });

    await makeService().query({ query: node });

    expect(readCachedQuery).not.toHaveBeenCalled();
    expect(runQuery).toHaveBeenCalledWith(expect.anything(), node, {
      refresh: "blocking",
    });
  });
});

describe("CanvasDataService.loadInsight", () => {
  beforeEach(() => {
    fetchInsightByShortId.mockReset();
  });

  // Both cases exercise the same result-shape coercion keyed off `queryKind`: a
  // trends-style insight returns SERIES OBJECTS (pass through untouched — wrapping
  // them reads every value as 0); a SQL insight returns ROWS (coerce scalars).
  const series = [
    { data: [1, 2, 3], days: ["a", "b", "c"], count: 6, label: "Signups" },
  ];
  it.each([
    {
      name: "trends-style series objects pass through untouched",
      queryKind: "TrendsQuery",
      columns: [],
      results: series,
      expectedColumns: [],
      expectedResults: series,
    },
    {
      name: "SQL scalar rows are coerced to 1-cell arrays",
      queryKind: "HogQLQuery",
      columns: ["count"],
      results: [123, [456]],
      expectedColumns: ["count"],
      expectedResults: [[123], [456]],
    },
  ])(
    "coerces the result shape by insight type: $name",
    async ({
      queryKind,
      columns,
      results,
      expectedColumns,
      expectedResults,
    }) => {
      fetchInsightByShortId.mockResolvedValue(
        insight({ queryKind, columns, results }),
      );

      const result = await makeService().loadInsight({ shortId: "abc123" });

      expect(result.columns).toEqual(expectedColumns);
      expect(result.results).toEqual(expectedResults);
    },
  );

  it("forwards the date-picker window as a filters_override", async () => {
    fetchInsightByShortId.mockResolvedValue(insight({}));

    await makeService().loadInsight({
      shortId: "abc123",
      dateRange: { date_from: "2026-01-01", date_to: "2026-02-01" },
    });

    expect(fetchInsightByShortId).toHaveBeenCalledWith(
      expect.anything(),
      "abc123",
      { dateRange: { date_from: "2026-01-01", date_to: "2026-02-01" } },
    );
  });

  it("forwards SQL variables alongside the date window", async () => {
    fetchInsightByShortId.mockResolvedValue(
      insight({ resolvedVariables: { product: "surveys" } }),
    );

    await makeService().loadInsight({
      shortId: "abc123",
      variables: { product: "surveys" },
    });

    expect(fetchInsightByShortId).toHaveBeenCalledWith(
      expect.anything(),
      "abc123",
      { dateRange: undefined, variables: { product: "surveys" } },
    );
  });

  // The API drops an override whose code_name matches nothing on the insight, and
  // ignores overrides entirely under sharing-token auth — both silently, leaving the
  // insight's own defaults to compute numbers that look real. Rendering another
  // product's revenue as this product's is worse than showing an error, so a
  // variable that didn't land has to reject.
  it.each([
    {
      name: "the insight has no such variable",
      resolvedVariables: { month: "2026-07-01" },
      expectedError: 'has no SQL variable "product"',
    },
    {
      name: "the override was ignored and the saved default came back",
      resolvedVariables: { product: "session_replay" },
      expectedError: "was not applied",
    },
  ])("rejects when $name", async ({ resolvedVariables, expectedError }) => {
    fetchInsightByShortId.mockResolvedValue(insight({ resolvedVariables }));

    await expect(
      makeService().loadInsight({
        shortId: "abc123",
        variables: { product: "surveys" },
      }),
    ).rejects.toThrow(expectedError);
  });

  it("accepts a non-string variable value the server echoes back", async () => {
    fetchInsightByShortId.mockResolvedValue(
      insight({ resolvedVariables: { threshold: 500, tiers: ["a", "b"] } }),
    );

    await expect(
      makeService().loadInsight({
        shortId: "abc123",
        variables: { threshold: 500, tiers: ["a", "b"] },
      }),
    ).resolves.toBeDefined();
  });

  it("rejects when the insight can't be found", async () => {
    fetchInsightByShortId.mockRejectedValue(
      new Error('Insight "nope" not found'),
    );

    await expect(
      makeService().loadInsight({ shortId: "nope" }),
    ).rejects.toThrow('Insight "nope" not found');
  });

  it("rejects oversized insight results", async () => {
    fetchInsightByShortId.mockResolvedValue(
      insight({ results: Array.from({ length: 1_001 }, () => [1]) }),
    );

    await expect(
      makeService().loadInsight({ shortId: "too-large" }),
    ).rejects.toThrow("result limit");
  });
});

describe("CanvasDataService.capture", () => {
  function captureService() {
    const authService = {
      getValidAccessToken: async () => ({ apiHost: "https://us.posthog.com" }),
      getState: () => ({ currentProjectId: 1 }),
    };
    const service = new CanvasDataService(authService as never, fakeLogger);
    vi.spyOn(
      service as unknown as { getProjectToken: () => Promise<string> },
      "getProjectToken",
    ).mockResolvedValue("phc_test");
    return service;
  }

  // Answers like capture v1: a 200 carries one result per event uuid.
  function answer(result: string | null, status = 200) {
    return vi
      .spyOn(globalThis, "fetch")
      .mockImplementation(async (_url, init) => {
        const uuid = JSON.parse(String(init?.body)).batch[0].uuid;
        const results = result === null ? {} : { [uuid]: { result } };
        return new Response(JSON.stringify({ results }), { status });
      });
  }

  afterEach(() => vi.restoreAllMocks());

  it("sends the event as a capture v1 batch with the project token", async () => {
    const fetchSpy = answer("ok");

    await expect(
      captureService().capture({
        event: "clicked",
        distinctId: "user-1",
        properties: { button: "go" },
      }),
    ).resolves.toEqual({ ok: true });

    const [url, init] = fetchSpy.mock.calls[0];
    expect(url).toBe("https://us.posthog.com/i/v1/analytics/events");
    expect(init?.headers).toMatchObject({
      Authorization: "Bearer phc_test",
      "PostHog-Attempt": "1",
    });
    expect(JSON.parse(String(init?.body)).batch[0]).toMatchObject({
      event: "clicked",
      distinct_id: "user-1",
      properties: { button: "go", $lib: "posthog-canvas" },
    });
  });

  it.each([
    {
      name: "a stored event",
      result: "ok",
      status: 200,
      expected: { ok: true },
    },
    {
      name: "a dropped event",
      result: "drop",
      status: 200,
      expected: { ok: false },
    },
  ])("resolves $name", async ({ result, status, expected }) => {
    answer(result, status);

    await expect(
      captureService().capture({ event: "clicked", distinctId: "user-1" }),
    ).resolves.toEqual(expected);
  });

  it.each([
    { name: "a reply without the event", result: null, status: 200 },
    { name: "a failed request", result: "ok", status: 500 },
  ])("rejects $name", async ({ result, status }) => {
    answer(result, status);

    await expect(
      captureService().capture({ event: "clicked", distinctId: "user-1" }),
    ).rejects.toThrow();
  });
});

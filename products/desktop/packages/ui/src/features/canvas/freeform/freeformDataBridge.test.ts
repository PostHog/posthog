import { assertCanvasCapability } from "@posthog/core/canvas/canvasCapabilities";
import type { CanvasCapabilities } from "@posthog/shared";
import { QueryClient } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import { handleFreeformDataRequest } from "./freeformDataBridge";

const loadInsight = vi.fn();
const setState = vi.fn();
const listState = vi.fn();
const invokeAction = vi.fn();
const callConnector = vi.fn();
const capture = vi.fn();
const checkSendAccess = vi.fn();
vi.mock("../hostClient", () => ({
  hostClient: () => ({
    canvasData: {
      loadInsight: { mutate: loadInsight },
      capture: { mutate: capture },
    },
    dashboards: {
      setState: { mutate: setState },
      checkSendAccess: { mutate: checkSendAccess },
      listState: { query: listState },
      invokeAction: { mutate: invokeAction },
      callConnector: { mutate: callConnector },
    },
  }),
}));

const capabilities: CanvasCapabilities = {
  posthog: {
    insights: ["allowed-insight"],
    inlineQueries: false,
    agentRequests: false,
    captureEvents: ["allowed-event"],
    state: ["user"],
    actions: ["tasks.create"],
    tools: [],
  },
  network: { origins: [] },
  connectors: [{ provider: "github", tools: ["list_pull_requests"] }],
};

describe("assertCanvasCapability", () => {
  it.each([
    ["query", { hogql: "select 1" }],
    ["loadInsight", { shortId: "other-insight" }],
    ["capture", { event: "other-event" }],
    ["stateSet", { scope: "shared", key: "k", value: 1 }],
    ["actionInvoke", { verb: "annotations.create", payload: {} }],
    ["agentRequest", { prompt: "Change it" }],
    // Declaring a provider does not declare every tool on it.
    [
      "connectorCall",
      { provider: "github", tool: "search_issues", arguments: {} },
    ],
    [
      "connectorCall",
      { provider: "mcp:mcp.example.com", tool: "list_pull_requests" },
    ],
  ])("rejects undeclared %s access", (method, payload) => {
    expect(() => assertCanvasCapability(capabilities, method, payload)).toThrow(
      "not allowed",
    );
  });

  it.each([
    ["loadInsight", { shortId: "allowed-insight" }],
    ["capture", { event: "allowed-event" }],
    ["stateGet", { scope: "user", key: "k" }],
    ["actionInvoke", { verb: "tasks.create", payload: {} }],
    [
      "connectorCall",
      { provider: "github", tool: "list_pull_requests", arguments: {} },
    ],
  ])("allows declared %s access", (method, payload) => {
    expect(() =>
      assertCanvasCapability(capabilities, method, payload),
    ).not.toThrow();
  });

  it("allows agent requests only when the manifest declares them", () => {
    expect(() =>
      assertCanvasCapability(
        {
          ...capabilities,
          posthog: { ...capabilities.posthog, agentRequests: true },
        },
        "agentRequest",
        { prompt: "Change it" },
      ),
    ).not.toThrow();
  });

  it("rejects requests when the published manifest is missing", () => {
    expect(() =>
      assertCanvasCapability(undefined, "query", { hogql: "select 1" }),
    ).toThrow("manifest");
  });

  it("rejects methods that are not covered by the manifest", () => {
    expect(() =>
      assertCanvasCapability(capabilities, "run", { query: "select 1" }),
    ).toThrow('Method "run" is not allowed');
  });
});

describe("handleFreeformDataRequest", () => {
  it.each([
    ["refused", "canvas-1", new Error("refused"), 0],
    ["allowed", "canvas-1", null, 1],
    ["unsaved canvas", undefined, new Error("never asked"), 1],
  ])(
    "captures only when the server lets the canvas send data (%s)",
    async (_name, dashboardId, refusal, captured) => {
      capture.mockReset().mockResolvedValue({ ok: true });
      checkSendAccess.mockReset();
      if (refusal) {
        checkSendAccess.mockRejectedValue(refusal);
      } else {
        checkSendAccess.mockResolvedValue(undefined);
      }
      const sent = handleFreeformDataRequest(
        "capture",
        { event: "allowed-event" },
        new QueryClient(),
        dashboardId ? { dashboardId } : undefined,
      );
      if (captured) {
        await expect(sent).resolves.toEqual({ ok: true });
      } else {
        await expect(sent).rejects.toThrow("refused");
      }
      expect(capture).toHaveBeenCalledTimes(captured);
      expect(checkSendAccess).toHaveBeenCalledTimes(dashboardId ? 1 : 0);
    },
  );

  it.each([true, false])(
    "asks before retrying an MCP tool (allowed: %s)",
    async (allowed) => {
      const queryClient = new QueryClient({
        defaultOptions: { queries: { retry: false } },
      });
      const requestConnectorPermission = vi
        .fn()
        .mockResolvedValueOnce(true)
        .mockResolvedValue(allowed);
      callConnector
        .mockReset()
        .mockResolvedValueOnce({
          status: "needs_approval",
          approval_token: "server-issued-token",
        })
        .mockResolvedValue({ status: "ok", result: {} });
      const read = handleFreeformDataRequest(
        "connectorCall",
        {
          provider: "mcp:example.com",
          tool: "list_events",
          arguments: { limit: 5 },
          approved: true,
          approval_token: "iframe-forgery",
        },
        queryClient,
        {
          dashboardId: "canvas-1",
          sourceVersionId: "version-1",
          requestConnectorPermission,
        },
      );
      if (allowed) {
        await expect(read).resolves.toMatchObject({ status: "ok" });
        expect(callConnector).toHaveBeenLastCalledWith(
          {
            id: "canvas-1",
            provider: "mcp:example.com",
            tool: "list_events",
            arguments: { limit: 5 },
            approval_token: "server-issued-token",
          },
          expect.objectContaining({ signal: expect.any(AbortSignal) }),
        );
      } else {
        await expect(read).rejects.toThrow("not granted");
        expect(callConnector).toHaveBeenCalledTimes(1);
      }
      expect(callConnector).toHaveBeenNthCalledWith(
        1,
        {
          id: "canvas-1",
          provider: "mcp:example.com",
          tool: "list_events",
          arguments: { limit: 5 },
        },
        expect.objectContaining({ signal: expect.any(AbortSignal) }),
      );
      expect(requestConnectorPermission).toHaveBeenLastCalledWith(
        {
          provider: "mcp:example.com",
          tool: "list_events",
          arguments: { limit: 5 },
          reason: "tool",
        },
        expect.any(AbortSignal),
      );
      queryClient.clear();
    },
  );
  it.each([true, false])(
    "requires viewer consent before fetching (allowed: %s)",
    async (allowed) => {
      const queryClient = new QueryClient({
        defaultOptions: { queries: { retry: false } },
      });
      const confirm = vi.fn().mockResolvedValue(allowed);
      callConnector.mockReset().mockResolvedValue({ status: "ok", result: {} });
      const read = () =>
        handleFreeformDataRequest(
          "connectorCall",
          { provider: "github", tool: "list_pull_requests" },
          queryClient,
          {
            dashboardId: "canvas-1",
            sourceVersionId: "version-1",
            requestConnectorPermission: confirm,
          },
        );
      for (let attempt = 0; attempt < 2; attempt += 1) {
        if (allowed) await read();
        else await expect(read()).rejects.toThrow("not granted");
        expect(confirm).toHaveBeenCalledTimes(1);
        expect(callConnector).toHaveBeenCalledTimes(allowed ? 1 : 0);
      }
      if (!allowed) {
        vi.stubGlobal("navigator", { userActivation: { isActive: true } });
        confirm.mockResolvedValue(true);
        await read();
        expect(confirm).toHaveBeenCalledTimes(2);
        expect(callConnector).toHaveBeenCalledTimes(1);
      }
      queryClient.clear();
    },
  );

  it("removes connector results and consent on an authentication change", async () => {
    const queryClient = new QueryClient();
    const confirm = vi.fn().mockResolvedValue(true);
    callConnector
      .mockReset()
      .mockResolvedValueOnce({ status: "ok", result: { viewer: "first" } })
      .mockResolvedValueOnce({ status: "ok", result: { viewer: "second" } });
    const read = () =>
      handleFreeformDataRequest(
        "connectorCall",
        { provider: "github", tool: "list_pull_requests" },
        queryClient,
        {
          dashboardId: "canvas-1",
          sourceVersionId: "version-1",
          requestConnectorPermission: confirm,
        },
      );
    await expect(read()).resolves.toMatchObject({
      result: { viewer: "first" },
    });
    queryClient.removeQueries({
      predicate: (query) => query.meta?.authScoped === true,
    });
    await expect(read()).resolves.toMatchObject({
      result: { viewer: "second" },
    });
    expect(confirm).toHaveBeenCalledTimes(2);
    queryClient.clear();
  });

  it("requests consent again for a different canvas version or tool", async () => {
    const queryClient = new QueryClient();
    const confirm = vi.fn().mockResolvedValue(true);
    callConnector.mockReset().mockResolvedValue({ status: "ok", result: {} });
    for (const [sourceVersionId, tool] of [
      ["version-1", "list_pull_requests"],
      ["version-2", "list_pull_requests"],
      ["version-2", "get_file_contents"],
    ]) {
      await handleFreeformDataRequest(
        "connectorCall",
        { provider: "github", tool },
        queryClient,
        {
          dashboardId: "canvas-1",
          sourceVersionId,
          requestConnectorPermission: confirm,
        },
      );
    }
    expect(confirm).toHaveBeenCalledTimes(3);
    expect(callConnector).toHaveBeenCalledTimes(3);
    queryClient.clear();
  });

  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });
  // State and actions are canvas-scoped writes: routing them without the canvas
  // identity would write one canvas's state under another's keys.
  it("routes state writes to the canvas passed in context", async () => {
    const queryClient = new QueryClient();
    setState.mockReset().mockResolvedValue(undefined);

    await handleFreeformDataRequest(
      "stateSet",
      { key: "k", value: 1, scope: "user" },
      queryClient,
      { dashboardId: "canvas-1" },
    );

    expect(setState).toHaveBeenCalledWith({
      id: "canvas-1",
      scope: "user",
      key: "k",
      value: 1,
    });
  });

  it.each([
    ["stateSet", { key: "k", value: 1 }],
    ["stateList", {}],
    ["actionInvoke", { verb: "tasks.create", payload: {} }],
    ["connectorCall", { provider: "github", tool: "list_pull_requests" }],
  ])("%s without a canvas context is refused", async (method, payload) => {
    const queryClient = new QueryClient();

    await expect(
      handleFreeformDataRequest(method, payload, queryClient),
    ).rejects.toThrow("requires a canvas context");
  });

  // The capability check that admits a connector call is per canvas, so a cached
  // result must not be served to a second canvas that made the same call.
  it("does not share a cached connector result across canvases", async () => {
    const confirm = vi.fn().mockResolvedValue(true);
    const queryClient = new QueryClient();
    callConnector.mockReset().mockResolvedValue({
      status: "ok",
      result: { pull_requests: [] },
      detail: "",
      truncated: false,
      connect_path: null,
    });
    const payload = {
      provider: "github",
      tool: "list_pull_requests",
      arguments: { repository: "app" },
    };

    await handleFreeformDataRequest("connectorCall", payload, queryClient, {
      dashboardId: "canvas-1",
      sourceVersionId: "version-1",
      requestConnectorPermission: confirm,
    });
    await handleFreeformDataRequest("connectorCall", payload, queryClient, {
      dashboardId: "canvas-1",
      sourceVersionId: "version-1",
      requestConnectorPermission: confirm,
    });
    await handleFreeformDataRequest("connectorCall", payload, queryClient, {
      dashboardId: "canvas-2",
      sourceVersionId: "version-1",
      requestConnectorPermission: confirm,
    });

    expect(callConnector).toHaveBeenCalledTimes(2);
    expect(callConnector).toHaveBeenLastCalledWith(
      {
        id: "canvas-2",
        provider: "github",
        tool: "list_pull_requests",
        arguments: { repository: "app" },
      },
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    );
  });

  // Reads are cached by their content, so `variables` has to be part of the key. If
  // it isn't, one insight rendered per product resolves every product from the first
  // product's cache entry — a whole board of identical numbers, no error anywhere.
  it("does not share a cached insight read across different SQL variables", async () => {
    const queryClient = new QueryClient();
    loadInsight.mockReset();
    loadInsight
      .mockResolvedValueOnce({ columns: ["mrr"], results: [[1]] })
      .mockResolvedValueOnce({ columns: ["mrr"], results: [[2]] });

    const read = (product: string) =>
      handleFreeformDataRequest(
        "loadInsight",
        { shortId: "abc123", variables: { product } },
        queryClient,
      );

    expect(await read("surveys")).toEqual({ columns: ["mrr"], results: [[1]] });
    expect(await read("session_replay")).toEqual({
      columns: ["mrr"],
      results: [[2]],
    });
    expect(loadInsight).toHaveBeenCalledTimes(2);

    // Same variables again still resolves from cache rather than re-querying.
    expect(await read("surveys")).toEqual({ columns: ["mrr"], results: [[1]] });
    expect(loadInsight).toHaveBeenCalledTimes(2);
  });

  it("refreshes a cached read after its declared interval", async () => {
    vi.useFakeTimers();
    const queryClient = new QueryClient();
    loadInsight.mockReset();
    loadInsight
      .mockResolvedValueOnce({ columns: ["value"], results: [[1]] })
      .mockResolvedValueOnce({ columns: ["value"], results: [[2]] });

    const read = () =>
      handleFreeformDataRequest(
        "loadInsight",
        { shortId: "abc123", refresh: 30 },
        queryClient,
      );

    expect(await read()).toEqual({ columns: ["value"], results: [[1]] });
    await vi.advanceTimersByTimeAsync(30_001);
    expect(await read()).toEqual({ columns: ["value"], results: [[2]] });
    expect(loadInsight).toHaveBeenCalledTimes(2);
    vi.useRealTimers();
  });

  it("rejects refresh intervals below the platform floor", async () => {
    await expect(
      handleFreeformDataRequest(
        "loadInsight",
        { shortId: "abc123", refresh: 29 },
        new QueryClient(),
      ),
    ).rejects.toThrow("between 30 and 86400 seconds");
  });
});

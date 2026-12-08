import { inject, injectable } from "inversify";
import {
  type CanvasBuildActionInput,
  type CanvasBuildLifecycle,
  type CanvasBuildRecord,
  canvasBuildRecordSchema,
} from "./canvasBuildSchemas";
import {
  type CanvasActionDefinition,
  type CanvasActionResult,
  type CanvasAvailability,
  type CanvasConnectorCallResult,
  type CanvasCreator,
  type CanvasDraft,
  type CanvasSource,
  type CanvasSourceProject,
  type CanvasStateEntry,
  type CanvasStateScope,
  type CanvasToolDefinition,
  type CanvasToolResult,
  type CanvasVersion,
  type CanvasView,
  canvasSourceProjectSchema,
  type DashboardRecord,
  type PublishProjectInput,
  type PublishProjectResult,
} from "./dashboardSchemas";
import {
  type CanvasAgentRequestResult,
  canvasAgentRequestResultSchema,
  FREEFORM_TEMPLATE_ID,
} from "./freeformSchemas";
import {
  type CanvasLayout,
  type CanvasLayoutResult,
  componentMetaSchema,
  type LayoutOperation,
} from "./gridLayoutSchemas";
import {
  PROJECT_API_CLIENT,
  type ProjectApiClient,
  ProjectApiError,
} from "./projectApiClient";

// Outlasts the backend's MCP call timeout, so a stalled write still reaches the
// viewer as the backend's "the change can still apply" answer.
const CANVAS_TOOL_TIMEOUT_MS = 60_000;

// A canvas as the PostHog canvases API returns it.
interface ApiCanvas {
  id: string;
  name: string;
  kind?: "freeform" | "grid" | "component";
  description?: string;
  component_meta?: unknown;
  channel: string;
  template_id: string;
  generation_task_id: string | null;
  pinned_at: string | null;
  current_version_id: string | null;
  published_build_id: string | null;
  created_by?: CanvasCreator | null;
  created_at: string;
  updated_at: string;
}

interface ApiVersion {
  id: string;
  parent_version_id: string | null;
  prompt: string | null;
  task_id: string | null;
  created_by?: ApiCanvas["created_by"];
  created_at: string;
}

interface ApiDraft {
  version_id: string;
  prompt: string | null;
  created_by?: ApiCanvas["created_by"];
  created_at: string;
  build_status: "queued" | "building" | "ready" | "failed" | null;
  build_id: string | null;
}

function creatorLabel(created_by: ApiCanvas["created_by"]): string | undefined {
  if (!created_by) return undefined;
  const name = [created_by.first_name, created_by.last_name]
    .filter(Boolean)
    .join(" ")
    .trim();
  return name || created_by.email || undefined;
}

function toEpoch(value: string | null | undefined): number | undefined {
  if (!value) return undefined;
  const parsed = Date.parse(value);
  return Number.isNaN(parsed) ? undefined : parsed;
}

function toRecord(api: ApiCanvas): DashboardRecord {
  // Fail-soft on the contract shape: a meta this client doesn't understand
  // renders as "not placeable", never a crashed record list.
  const meta = componentMetaSchema.safeParse(api.component_meta);
  return {
    id: api.id,
    channelId: api.channel,
    name: api.name,
    kind: api.kind ?? "freeform",
    description: api.description ?? "",
    componentMeta: meta.success ? meta.data : null,
    templateId: api.template_id || FREEFORM_TEMPLATE_ID,
    generationTaskId: api.generation_task_id,
    createdBy: creatorLabel(api.created_by),
    createdByUuid: api.created_by?.uuid,
    createdByUser: api.created_by ?? undefined,
    createdAt: toEpoch(api.created_at) ?? 0,
    updatedAt: toEpoch(api.updated_at) ?? 0,
    pinnedAt: toEpoch(api.pinned_at),
    currentVersionId: api.current_version_id,
    publishedBuildId: api.published_build_id,
  };
}

// The snake→camel field mapping for a build row from the builds endpoints.
function buildRecordInput(build: Record<string, unknown>) {
  return {
    id: build.id,
    sourceVersionId: build.source_version_id,
    buildStatus: build.build_status,
    diagnostics: build.diagnostics ?? [],
    manifest: build.manifest ?? null,
    artifactUrl: build.artifact_url,
    pinned: build.pinned,
    createdAt: build.created_at,
    finishedAt: build.finished_at,
  };
}

function toBuildRecord(build: Record<string, unknown>): CanvasBuildRecord {
  return canvasBuildRecordSchema.parse(buildRecordInput(build));
}

function tryToBuildRecord(
  build: Record<string, unknown>,
): CanvasBuildRecord | null {
  const parsed = canvasBuildRecordSchema.safeParse(buildRecordInput(build));
  return parsed.success ? parsed.data : null;
}

// One placed component's renderable build, as the layout/view endpoints return it.
interface ApiComponentLifecycle {
  canvas_id: string;
  requested_version_id: string | null;
  published_build_id: string | null;
  current_version_id: string | null;
  builds: Record<string, unknown>[];
}

function toComponentLifecycleSeed(entry: ApiComponentLifecycle): {
  canvasId: string;
  requestedVersionId: string | null;
  lifecycle: CanvasBuildLifecycle;
} {
  return {
    canvasId: entry.canvas_id,
    requestedVersionId: entry.requested_version_id,
    lifecycle: {
      publishedBuildId: entry.published_build_id,
      currentVersionId: entry.current_version_id,
      builds: entry.builds
        .map(tryToBuildRecord)
        .filter((build): build is CanvasBuildRecord => build !== null),
    },
  };
}

/**
 * Canvases backed by the PostHog canvases API. A canvas is a first-class row
 * filed into a backend channel; its source is versioned per publish
 * (source/versions endpoints) and its rendered output is the published
 * build's artifact (builds endpoints).
 */
@injectable()
export class DashboardsService {
  constructor(
    @inject(PROJECT_API_CLIENT)
    private readonly api: ProjectApiClient,
  ) {}

  async list(channelId: string): Promise<DashboardRecord[]> {
    const rows = await this.api.listPaginated<ApiCanvas>(
      `canvases/?channel=${encodeURIComponent(channelId)}`,
      "list canvases",
      { limit: 200 },
    );
    return rows.map(toRecord);
  }

  // Null for both "no such canvas here" (404) and "its space is not shared with
  // you" (403): neither is an error the caller can retry, and `availability`
  // names which one it was for the surface that has to explain it.
  async get(id: string): Promise<DashboardRecord | null> {
    const res = await this.api.fetch(`canvases/${encodeURIComponent(id)}/`);
    if (res.status === 404 || res.status === 403) return null;
    if (!res.ok) throw new Error(`Failed to load canvas (${res.status})`);
    return toRecord((await res.json()) as ApiCanvas);
  }

  // Why a canvas would not open. Read on the dead-end path only, so it costs a
  // request nobody makes while canvases are opening normally.
  async availability(id: string): Promise<CanvasAvailability> {
    const res = await this.api.fetch(`canvases/${encodeURIComponent(id)}/`);
    if (res.ok) return "ok";
    if (res.status === 403) return "no_access";
    if (res.status === 404) return "missing";
    throw new Error(`Failed to load canvas (${res.status})`);
  }

  // Everything needed to open a canvas, in one round trip: the record, the
  // live build (signed artifact URL included), and, when there is nothing
  // built to render, the head source (freeform/component) or layout (grid).
  async view(id: string): Promise<CanvasView> {
    const body = await this.api.revalidatedJson<{
      canvas: ApiCanvas;
      published_build: Record<string, unknown> | null;
      current_version_id: string | null;
      has_active_build: boolean;
      source?: unknown;
      layout?: CanvasLayout | null;
      component_lifecycles?: ApiComponentLifecycle[];
    }>(`canvases/${encodeURIComponent(id)}/view/`, "load canvas view");
    const publishedBuild = body.published_build
      ? tryToBuildRecord(body.published_build)
      : null;
    const source = canvasSourceProjectSchema.nullish().safeParse(body.source);
    return {
      record: toRecord(body.canvas),
      publishedBuild,
      currentVersionId: body.current_version_id ?? null,
      hasActiveBuild: body.has_active_build ?? false,
      source: source.success ? (source.data ?? null) : null,
      layout: body.layout ?? null,
      componentLifecycles: body.component_lifecycles?.map(
        toComponentLifecycleSeed,
      ),
    };
  }

  // The component store: component-kind canvases across every channel visible
  // to the caller, optionally narrowed by a name/description search.
  async listComponents(input: { search?: string }): Promise<DashboardRecord[]> {
    const search = input.search
      ? `&search=${encodeURIComponent(input.search)}`
      : "";
    const rows = await this.api.listPaginated<ApiCanvas>(
      `canvases/?kind=component${search}`,
      "list canvas components",
      { limit: 200 },
    );
    return rows.map(toRecord);
  }

  async listAll(): Promise<DashboardRecord[]> {
    const rows = await this.api.listPaginated<ApiCanvas>(
      "canvases/",
      "list all canvases",
      { limit: 500 },
    );
    return rows.map(toRecord).filter((record) => record.kind !== "component");
  }

  async create(input: {
    channelId: string;
    name: string;
    templateId?: string;
  }): Promise<DashboardRecord> {
    const api = await this.api.json<ApiCanvas>(`canvases/`, "create canvas", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        channel_id: input.channelId,
        name: input.name,
        template_id: input.templateId ?? FREEFORM_TEMPLATE_ID,
      }),
    });
    return toRecord(api);
  }

  // Get-or-create the caller's home canvas: a grid canvas in their personal
  // channel, pointed at by their home preference. Idempotent.
  async home(): Promise<DashboardRecord> {
    const api = await this.api.json<ApiCanvas>(
      `canvases/home/`,
      "provision home canvas",
      { method: "POST" },
    );
    return toRecord(api);
  }

  // Read a grid canvas's layout document — the head, or a historical version.
  // The head read also asks for the placed components' renderable builds, so a
  // grid renders from this one call instead of one builds fetch per placement.
  // Version browsing skips them: nothing consumes an old layout's lifecycles,
  // and an unpinned placement would resolve to TODAY's build anyway.
  async getLayout(input: {
    id: string;
    versionId?: string;
  }): Promise<CanvasLayoutResult> {
    const suffix = input.versionId
      ? `?version_id=${encodeURIComponent(input.versionId)}`
      : "?include_components=true";
    const body = await this.api.revalidatedJson<{
      layout: CanvasLayout;
      current_version_id: string | null;
      component_lifecycles?: ApiComponentLifecycle[];
    }>(
      `canvases/${encodeURIComponent(input.id)}/layout/${suffix}`,
      "load canvas layout",
    );
    return {
      layout: body.layout,
      currentVersionId: body.current_version_id,
      // Absent on servers that predate include_components; tiles then fall
      // back to their own builds fetch.
      componentLifecycles: body.component_lifecycles?.map(
        toComponentLifecycleSeed,
      ),
    };
  }

  // Publish a complete layout document as the grid canvas's new head. Live
  // immediately — layout is data, no build runs.
  async publishLayout(input: {
    id: string;
    layout: CanvasLayout;
    prompt?: string;
    expectedCurrentVersionId: string | null;
  }): Promise<CanvasLayoutResult> {
    const body = await this.api.json<{
      layout: CanvasLayout;
      current_version_id: string;
    }>(
      `canvases/${encodeURIComponent(input.id)}/layout/publish/`,
      "publish canvas layout",
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          layout: input.layout,
          prompt: input.prompt,
          expected_current_version_id: input.expectedCurrentVersionId,
        }),
      },
    );
    return { layout: body.layout, currentVersionId: body.current_version_id };
  }

  // Apply surgical operations to the grid canvas's current layout — the
  // default write path, guarded so concurrent edits conflict (409) instead of
  // silently merging.
  async patchLayout(input: {
    id: string;
    operations: LayoutOperation[];
    prompt?: string;
    expectedCurrentVersionId: string | null;
  }): Promise<CanvasLayoutResult> {
    const body = await this.api.json<{
      layout: CanvasLayout;
      current_version_id: string;
    }>(
      `canvases/${encodeURIComponent(input.id)}/layout/patch/`,
      "patch canvas layout",
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          operations: input.operations,
          prompt: input.prompt,
          expected_current_version_id: input.expectedCurrentVersionId,
        }),
      },
    );
    return { layout: body.layout, currentVersionId: body.current_version_id };
  }

  private async patch(
    id: string,
    body: Record<string, unknown>,
    errorLabel: string,
  ): Promise<DashboardRecord> {
    const api = await this.api.json<ApiCanvas>(
      `canvases/${encodeURIComponent(id)}/`,
      errorLabel,
      {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      },
    );
    return toRecord(api);
  }

  // Record (or clear, when taskId is null) the task currently generating this
  // canvas.
  setGenerationTask(input: {
    id: string;
    taskId: string | null;
  }): Promise<DashboardRecord> {
    return this.patch(
      input.id,
      { generation_task_id: input.taskId },
      "set generation task",
    );
  }

  // Pin (or unpin) a canvas to its channel (shared across users).
  setPinned(input: { id: string; pinned: boolean }): Promise<DashboardRecord> {
    return this.patch(input.id, { pinned: input.pinned }, "set pin");
  }

  file(input: { id: string; channelId: string }): Promise<DashboardRecord> {
    return this.patch(
      input.id,
      { channel_id: input.channelId },
      "file canvas to space",
    );
  }

  // File a rendering error in the canvas's authoring-task thread (the server
  // dedupes per build and error type). Best-effort: a report must never affect
  // the render, and backends without the endpoint just refuse it, so every
  // failure is swallowed.
  async reportError(input: {
    id: string;
    buildId: string;
    errorType: string;
  }): Promise<void> {
    try {
      await this.api.fetch(
        `canvases/${encodeURIComponent(input.id)}/report_error/`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            build_id: input.buildId,
            error_type: input.errorType,
          }),
        },
      );
    } catch {
      // Advisory call — rendering carries on regardless.
    }
  }

  // The canvas's readable ph.state entries: shared ones plus the caller's own
  // user-scoped ones. Optionally narrowed to one scope.
  async listState(input: {
    id: string;
    scope?: CanvasStateScope;
  }): Promise<CanvasStateEntry[]> {
    const suffix = input.scope
      ? `?scope=${encodeURIComponent(input.scope)}`
      : "";
    const body = await this.api.json<{
      entries: Array<{
        scope: CanvasStateScope;
        key: string;
        value: unknown;
        updated_at: string;
      }>;
    }>(
      `canvases/${encodeURIComponent(input.id)}/state/${suffix}`,
      "read canvas state",
    );
    return body.entries.map((entry) => ({
      scope: entry.scope,
      key: entry.key,
      value: entry.value,
      updatedAt: entry.updated_at,
    }));
  }

  // Write one ph.state key; a null value deletes it (the 204 path).
  async setState(input: {
    id: string;
    scope: CanvasStateScope;
    key: string;
    value: unknown;
  }): Promise<void> {
    const res = await this.api.fetch(
      `canvases/${encodeURIComponent(input.id)}/state/set/`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          scope: input.scope,
          key: input.key,
          value: input.value ?? null,
        }),
      },
    );
    if (!res.ok) {
      const detail = await res
        .json()
        .then((body) => (body as { detail?: string }).detail ?? null)
        .catch(() => null);
      throw new ProjectApiError(
        detail ?? `Failed to write canvas state (${res.status})`,
        res.status,
      );
    }
  }

  async checkReadAccess(input: {
    id: string;
    sourceVersionId?: string;
    query?: Record<string, unknown>;
    insightShortId?: string;
  }): Promise<void> {
    const res = await this.api.fetch(
      `canvases/${encodeURIComponent(input.id)}/read_access/`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          ...(input.query != null
            ? { query: input.query }
            : { insight_short_id: input.insightShortId }),
          ...(input.sourceVersionId
            ? { source_version_id: input.sourceVersionId }
            : {}),
        }),
      },
    );
    if (!res.ok) {
      const detail = await res
        .json()
        .then((body) => (body as { detail?: string }).detail ?? null)
        .catch(() => null);
      throw new ProjectApiError(
        detail ?? `This canvas can't read this data (${res.status})`,
        res.status,
      );
    }
  }

  // The action registry: every verb a canvas may declare and invoke.
  async listActions(): Promise<CanvasActionDefinition[]> {
    const body = await this.api.json<{ actions: CanvasActionDefinition[] }>(
      `canvases/actions/`,
      "list canvas actions",
    );
    return body.actions;
  }

  // Invoke one registered action verb as the viewer.
  async invokeAction(input: {
    id: string;
    verb: string;
    payload: Record<string, unknown>;
  }): Promise<CanvasActionResult> {
    const res = await this.api.fetch(
      `canvases/${encodeURIComponent(input.id)}/actions/invoke/`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ verb: input.verb, payload: input.payload }),
      },
    );
    const body = (await res.json().catch(() => ({}))) as {
      detail?: string;
      verb?: string;
      result?: Record<string, unknown>;
    };
    if (!res.ok) {
      throw new ProjectApiError(
        body.detail ?? `Failed to invoke canvas action (${res.status})`,
        res.status,
      );
    }
    return { verb: body.verb ?? input.verb, result: body.result ?? {} };
  }

  // The PostHog MCP tools a canvas may declare, from the action registry.
  async listTools(): Promise<CanvasToolDefinition[]> {
    const body = await this.api.json<{ tools?: CanvasToolDefinition[] }>(
      `canvases/actions/`,
      "list canvas tools",
    );
    return body.tools ?? [];
  }

  // Run one declared PostHog MCP tool as the viewer.
  async invokeTool(input: {
    id: string;
    tool: string;
    arguments: Record<string, unknown>;
  }): Promise<CanvasToolResult> {
    const res = await this.api.fetch(
      `canvases/${encodeURIComponent(input.id)}/tools/invoke/`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ tool: input.tool, arguments: input.arguments }),
        signal: AbortSignal.timeout(CANVAS_TOOL_TIMEOUT_MS),
      },
    );
    const body = (await res.json().catch(() => ({}))) as {
      detail?: string;
      tool?: string;
      result?: Record<string, unknown>;
    };
    if (!res.ok) {
      throw new ProjectApiError(
        body.detail ?? `Failed to run canvas tool (${res.status})`,
        res.status,
      );
    }
    return { tool: body.tool ?? input.tool, result: body.result ?? {} };
  }

  // Call one declared connector tool as the viewer.
  async callConnector(input: {
    approval_token?: string;
    id: string;
    provider: string;
    tool: string;
    arguments: Record<string, unknown>;
  }): Promise<CanvasConnectorCallResult> {
    const res = await this.api.fetch(
      `canvases/${encodeURIComponent(input.id)}/connectors/call/`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          provider: input.provider,
          tool: input.tool,
          arguments: input.arguments,
          approval_token: input.approval_token,
        }),
      },
    );
    const body = (await res.json().catch(() => ({}))) as {
      detail?: string;
    } & Partial<CanvasConnectorCallResult>;
    if (!res.ok) {
      throw new ProjectApiError(
        body.detail ?? `Failed to call canvas connector (${res.status})`,
        res.status,
      );
    }
    return {
      status: body.status ?? "upstream_error",
      result: body.result ?? null,
      detail: body.detail ?? "",
      truncated: body.truncated ?? false,
      connect_path: body.connect_path ?? null,
    };
  }

  rename(input: { id: string; name: string }): Promise<DashboardRecord> {
    return this.patch(input.id, { name: input.name }, "rename canvas");
  }

  async publishProject(
    input: PublishProjectInput,
  ): Promise<PublishProjectResult> {
    const res = await this.api.fetch(
      `canvases/${encodeURIComponent(input.id)}/publish/`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          project: input.project,
          prompt: input.prompt ?? "Edited blocks",
          expected_current_version_id: input.expectedCurrentVersionId,
        }),
      },
    );
    const body = (await res.json().catch(() => ({}))) as {
      detail?: string;
      attr?: string | null;
      current_version_id?: string | null;
      diagnostics?: Array<{
        severity?: string;
        message?: string;
        path?: string;
      }>;
    };
    if (res.status === 409) {
      return {
        status: "conflict",
        currentVersionId: body.current_version_id ?? null,
      };
    }
    if (!res.ok || !body.current_version_id) {
      const firstError = body.diagnostics?.find(
        (diagnostic) => diagnostic.severity === "error" && diagnostic.message,
      );
      const reason = firstError
        ? `${firstError.path ? `${firstError.path}: ` : ""}${firstError.message}`
        : body.attr
          ? `${body.attr}: ${body.detail}`
          : body.detail;
      throw new ProjectApiError(
        reason ?? `Failed to save the canvas (${res.status})`,
        res.status,
      );
    }
    return { status: "saved", currentVersionId: body.current_version_id };
  }

  // Read the canvas's source project — the head, or a historical version.
  async getSource(input: {
    id: string;
    versionId?: string;
  }): Promise<CanvasSource> {
    const suffix = input.versionId
      ? `?version_id=${encodeURIComponent(input.versionId)}`
      : "";
    const body = await this.api.json<{
      project: CanvasSourceProject;
      current_version_id: string | null;
    }>(
      `canvases/${encodeURIComponent(input.id)}/source/${suffix}`,
      "load canvas source",
    );
    return { project: body.project, currentVersionId: body.current_version_id };
  }

  // The canvas's version history, newest first (metadata only).
  async listVersions(id: string): Promise<CanvasVersion[]> {
    const rows = await this.api.listPaginated<ApiVersion>(
      `canvases/${encodeURIComponent(id)}/versions/`,
      "list canvas versions",
      { limit: 100 },
    );
    return rows.map((row) => ({
      id: row.id,
      parentVersionId: row.parent_version_id,
      prompt: row.prompt,
      taskId: row.task_id,
      createdBy: creatorLabel(row.created_by),
      createdByUuid: row.created_by?.uuid,
      createdAt: toEpoch(row.created_at) ?? 0,
    }));
  }

  // The canvas's staged drafts, newest first, each with its latest build status.
  async listDrafts(id: string): Promise<CanvasDraft[]> {
    const rows = await this.api.json<ApiDraft[]>(
      `canvases/${encodeURIComponent(id)}/drafts/`,
      "list canvas drafts",
    );
    return rows.map((row) => ({
      versionId: row.version_id,
      prompt: row.prompt,
      createdBy: creatorLabel(row.created_by),
      createdAt: toEpoch(row.created_at) ?? 0,
      buildStatus: row.build_status,
      buildId: row.build_id,
    }));
  }

  // Make a draft version the canvas's live head (adopting its ready build, or
  // rebuilding when the artifacts aged out). Returns the now-live build.
  async promoteDraft(input: {
    id: string;
    versionId: string;
    expectedCurrentVersionId: string | null;
  }): Promise<CanvasBuildRecord> {
    const build = await this.api.json<Record<string, unknown>>(
      `canvases/${encodeURIComponent(input.id)}/promote/`,
      "promote canvas draft",
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          version_id: input.versionId,
          expected_current_version_id: input.expectedCurrentVersionId,
        }),
      },
    );
    return toBuildRecord(build);
  }

  // Move the canvas's head back to an existing version and rebuild it.
  async revertToVersion(input: {
    id: string;
    versionId: string;
    expectedCurrentVersionId: string | null;
  }): Promise<CanvasBuildRecord> {
    const build = await this.api.json<Record<string, unknown>>(
      `canvases/${encodeURIComponent(input.id)}/revert/`,
      "revert canvas",
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          version_id: input.versionId,
          expected_current_version_id: input.expectedCurrentVersionId,
        }),
      },
    );
    return toBuildRecord(build);
  }

  // Read a canvas's build lifecycle (pointers + recent builds). Publishing
  // queues a build server-side; callers poll this until it settles.
  async getBuilds(input: {
    id: string;
    versionId?: string;
  }): Promise<CanvasBuildLifecycle> {
    // slim keeps the payload to render state (live + head + in-flight builds)
    // because this endpoint is polled every couple of seconds during builds.
    // Servers that predate the param ignore it and answer in full.
    const suffix = input.versionId
      ? `?version_id=${encodeURIComponent(input.versionId)}&scope=slim`
      : "?scope=slim";
    const body = await this.api.revalidatedJson<{
      published_build_id: string | null;
      current_version_id: string | null;
      builds: Record<string, unknown>[];
    }>(
      `canvases/${encodeURIComponent(input.id)}/builds/${suffix}`,
      "load canvas builds",
    );
    // Each build row is already validated by tryToBuildRecord; this endpoint is
    // polled every couple of seconds during builds, so don't re-run the whole
    // lifecycle schema (which would zod-parse every record a second time).
    return {
      publishedBuildId: body.published_build_id ?? null,
      currentVersionId: body.current_version_id ?? null,
      builds: body.builds
        .map(tryToBuildRecord)
        .filter((build): build is CanvasBuildRecord => build !== null),
    };
  }

  async actOnBuild(input: CanvasBuildActionInput): Promise<CanvasBuildRecord> {
    const build = await this.api.json<Record<string, unknown>>(
      `canvases/${encodeURIComponent(input.id)}/builds/action/`,
      "update canvas build",
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ action: input.action, build_id: input.buildId }),
      },
    );
    return toBuildRecord(build);
  }

  async delete(id: string): Promise<void> {
    const res = await this.api.fetch(`canvases/${encodeURIComponent(id)}/`, {
      method: "DELETE",
    });
    // Already gone is a successful delete; surface anything else.
    if (!res.ok && res.status !== 404) {
      throw new Error(`Failed to delete canvas (${res.status})`);
    }
  }

  async requestAgent(input: {
    id: string;
    prompt: string;
  }): Promise<CanvasAgentRequestResult> {
    const res = await this.api.fetch(
      `canvases/${encodeURIComponent(input.id)}/request_agent/`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ prompt: input.prompt }),
      },
    );
    const body = (await res.json().catch(() => ({}))) as {
      detail?: string;
      request_outcome?: string;
      task_id?: string;
    };
    // The backend answers quota, capability, and missing-task refusals with a
    // structured `detail`; surface it so the viewer sees the reason, not a bare
    // status code.
    if (!res.ok) {
      throw new ProjectApiError(
        body.detail ?? `Failed to request canvas agent (${res.status})`,
        res.status,
      );
    }
    return canvasAgentRequestResultSchema.parse({
      requestOutcome: body.request_outcome,
      taskId: body.task_id,
    });
  }
}

import { afterEach, beforeEach, describe, expect, it } from "vitest";
import {
  enabledLocalTools,
  LOCAL_TOOLS,
  LOCAL_TOOLS_MCP_NAME,
  qualifiedLocalToolName,
} from "./index";

describe("local-tools registry", () => {
  const savedSandbox = process.env.IS_SANDBOX;

  beforeEach(() => {
    // isCloudRun also keys off IS_SANDBOX; clear it so meta.environment is the
    // only cloud signal under test.
    delete process.env.IS_SANDBOX;
  });

  afterEach(() => {
    if (savedSandbox === undefined) {
      delete process.env.IS_SANDBOX;
    } else {
      process.env.IS_SANDBOX = savedSandbox;
    }
  });

  it("registers tools with unique names", () => {
    const names = LOCAL_TOOLS.map((t) => t.name);
    expect(new Set(names).size).toBe(names.length);
  });

  it("qualifies tool names under the general server", () => {
    expect(qualifiedLocalToolName("git_signed_commit")).toBe(
      `mcp__${LOCAL_TOOLS_MCP_NAME}__git_signed_commit`,
    );
  });

  it.each([
    {
      name: "cloud run with a token",
      meta: { environment: "cloud" as const },
      token: "ghs_x",
      expected: true,
    },
    {
      name: "cloud run without a token (resolved lazily at call time)",
      meta: { environment: "cloud" as const },
      token: undefined,
      expected: true,
    },
    {
      name: "desktop run with a token",
      meta: { environment: "local" as const },
      token: "ghs_x",
      expected: false,
    },
    {
      name: "desktop run without a token",
      meta: { environment: "local" as const },
      token: undefined,
      expected: false,
    },
  ])("exposes git_signed_commit in $name", ({ meta, token, expected }) => {
    const tools = enabledLocalTools({ cwd: "/repo", token }, meta);
    const hasSignedCommit = tools.some((t) => t.name === "git_signed_commit");
    expect(hasSignedCommit).toBe(expected);
  });

  it.each([
    {
      name: "cloud run bound to a task run",
      meta: { environment: "cloud" as const },
      ctx: { cwd: "/repo", taskId: "task-1", taskRunId: "run-1" },
      expected: true,
    },
    {
      name: "cloud run without a task run id",
      meta: { environment: "cloud" as const },
      ctx: { cwd: "/repo", taskId: "task-1" },
      expected: false,
    },
    {
      name: "desktop run bound to a task run",
      meta: { environment: "local" as const },
      ctx: { cwd: "/repo", taskId: "task-1", taskRunId: "run-1" },
      expected: false,
    },
  ])("exposes task_summary_update in $name", ({ meta, ctx, expected }) => {
    const tools = enabledLocalTools(ctx, meta);
    const hasSummaryTool = tools.some((t) => t.name === "task_summary_update");
    expect(hasSummaryTool).toBe(expected);
  });

  it.each([
    { provider: undefined, gitlab: false },
    { provider: "github", gitlab: false },
    { provider: "gitlab", gitlab: true },
  ])(
    "swaps the GitHub git tools for the GitLab MR tool when POSTHOG_GIT_PROVIDER=$provider",
    ({ provider, gitlab }) => {
      const saved = process.env.POSTHOG_GIT_PROVIDER;
      if (provider === undefined) delete process.env.POSTHOG_GIT_PROVIDER;
      else process.env.POSTHOG_GIT_PROVIDER = provider;
      try {
        const names = enabledLocalTools(
          { cwd: "/repo" },
          { environment: "cloud" },
        ).map((t) => t.name);
        for (const githubTool of [
          "git_signed_commit",
          "git_signed_merge",
          "git_signed_rewrite",
          "gh_stack",
        ]) {
          expect(names.includes(githubTool)).toBe(!gitlab);
        }
        expect(names.includes("gitlab_merge_request")).toBe(gitlab);
      } finally {
        if (saved === undefined) delete process.env.POSTHOG_GIT_PROVIDER;
        else process.env.POSTHOG_GIT_PROVIDER = saved;
      }
    },
  );

  it("hides the tools that touch the sandbox from a tool-only cloud run", () => {
    const names = enabledLocalTools(
      { cwd: "/repo", token: "ghs_x", taskId: "task-1", taskRunId: "run-1" },
      { environment: "cloud", channelMode: true, toolOnly: true },
    ).map((t) => t.name);

    expect(names.sort()).toEqual(["show_actions", "task_summary_update"]);
  });

  it("does not treat legacy taskRunId-only metadata as cloud", () => {
    const tools = enabledLocalTools({ cwd: "/repo", token: undefined }, {
      taskRunId: "run-1",
    } as unknown as { environment?: "local" | "cloud" });
    const hasSignedCommit = tools.some((t) => t.name === "git_signed_commit");
    expect(hasSignedCommit).toBe(false);
  });
});

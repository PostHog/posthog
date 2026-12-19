import type { Task } from "@posthog/shared/domain-types";
import { QueryClient } from "@tanstack/react-query";
import { describe, expect, it } from "vitest";
import type { GitCacheKeyProvider } from "../gitCacheProvider";
import { getSuggestedBranchName } from "./getSuggestedBranchName";

const provider = {
  gitQueryKey: (proc: string, input?: Record<string, unknown>) => [
    "git",
    proc,
    input,
  ],
} as unknown as GitCacheKeyProvider;

function clientWith(branches?: string[]): QueryClient {
  const queryClient = new QueryClient();
  queryClient.setQueryData<Task[]>(
    ["tasks", "list"],
    [{ id: "task-1", title: "Fix login", task_number: 42 } as Task],
  );
  if (branches) {
    queryClient.setQueryData(
      provider.gitQueryKey("getAllBranches", { directoryPath: "/repo" }),
      branches,
    );
  }
  return queryClient;
}

describe("getSuggestedBranchName", () => {
  it("starts the name with the prefix it is given", () => {
    expect(
      getSuggestedBranchName(clientWith(), provider, "task-1", "team/raj/"),
    ).toBe("team/raj/fix-login");
    expect(getSuggestedBranchName(clientWith(), provider, "task-1", "")).toBe(
      "fix-login",
    );
  });

  it("steps past a branch the repo already has under that prefix", () => {
    expect(
      getSuggestedBranchName(
        clientWith(["raj/fix-login"]),
        provider,
        "task-1",
        "raj/",
        "/repo",
      ),
    ).toBe("raj/fix-login-2");
  });
});

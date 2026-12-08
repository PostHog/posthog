import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook, waitFor } from "@testing-library/react";
import type { PropsWithChildren } from "react";
import { describe, expect, it, vi } from "vitest";

const { listOrganizationMembersWithStatus } = vi.hoisted(() => ({
  listOrganizationMembersWithStatus: vi.fn(
    async ({
      excludeServiceAccounts,
    }: {
      excludeServiceAccounts: boolean;
    }) => ({
      members: [
        {
          user: {
            id: 1,
            uuid: "human",
            email: "alex@example.com",
            first_name: "Alex",
          },
        },
        ...(!excludeServiceAccounts
          ? [
              {
                user: {
                  id: 2,
                  uuid: "automation",
                  email: "automation@example.com",
                  first_name: "Automation",
                },
              },
            ]
          : []),
      ],
      isComplete: true,
    }),
  ),
}));

vi.mock("@posthog/ui/features/auth/store", () => ({
  useAuthStateValue: () => "org-1",
}));
vi.mock("@posthog/ui/features/auth/authClient", () => ({
  useOptionalAuthenticatedClient: () => ({ listOrganizationMembersWithStatus }),
}));
vi.mock("@posthog/ui/features/auth/useCurrentUser", () => ({
  AUTH_SCOPED_QUERY_META: { authScoped: true },
}));

import { useOrgMembers } from "./useOrgMembers";

describe("useOrgMembers", () => {
  it("keeps inclusive identity lookups and human-only pickers in separate caches", async () => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const wrapper = ({ children }: PropsWithChildren) => (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    );
    const { result, unmount } = renderHook(
      () => ({
        all: useOrgMembers(),
        humans: useOrgMembers({ excludeServiceAccounts: true }),
      }),
      { wrapper },
    );

    await waitFor(() => {
      expect(result.current.all.members.map(({ id }) => id)).toEqual([1, 2]);
      expect(result.current.humans.members.map(({ id }) => id)).toEqual([1]);
    });
    expect(result.current.all.isComplete).toBe(true);
    expect(result.current.humans.isComplete).toBe(true);
    unmount();
    queryClient.clear();
  });
});

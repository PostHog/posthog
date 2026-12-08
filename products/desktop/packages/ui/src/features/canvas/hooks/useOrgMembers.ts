import type { UserBasic } from "@posthog/shared/domain-types";
import { useAuthStateValue } from "@posthog/ui/features/auth/store";
import { userDisplayName } from "@posthog/ui/features/canvas/utils/userDisplay";
import { useAuthenticatedQuery } from "@posthog/ui/hooks/useAuthenticatedQuery";
import { useMemo } from "react";

// Membership churn is slow; one fetch per session window is plenty.
const ORG_MEMBERS_STALE_MS = 5 * 60_000;

const orgMembersQueryKey = (
  orgId: string | null,
  excludeServiceAccounts: boolean,
) => ["org-members", orgId, excludeServiceAccounts] as const;

/** Members of the current organization, sorted by display name. */
export function useOrgMembers(options?: {
  enabled?: boolean;
  excludeServiceAccounts?: boolean;
}): {
  members: UserBasic[];
  error: Error | null;
  isLoading: boolean;
  isError: boolean;
  isComplete: boolean;
  refetch: () => void;
} {
  const currentOrgId = useAuthStateValue((state) => state.currentOrgId);
  const excludeServiceAccounts = options?.excludeServiceAccounts ?? false;
  const query = useAuthenticatedQuery(
    orgMembersQueryKey(currentOrgId, excludeServiceAccounts),
    (client) =>
      client.listOrganizationMembersWithStatus({ excludeServiceAccounts }),
    {
      enabled: options?.enabled ?? true,
      staleTime: ORG_MEMBERS_STALE_MS,
    },
  );
  const members = useMemo(
    () =>
      (query.data?.members ?? [])
        .map((member) => member.user)
        .filter((user) => !!user?.email)
        .sort((a, b) => userDisplayName(a).localeCompare(userDisplayName(b))),
    [query.data],
  );
  return {
    members,
    error: query.error ?? null,
    isLoading: query.isLoading,
    isError: query.isError,
    isComplete: query.data?.isComplete ?? false,
    refetch: () => {
      void query.refetch();
    },
  };
}

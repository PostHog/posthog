import { useHostTRPC } from "@posthog/host-router/react";
import { useQuery } from "@tanstack/react-query";

export function useCanvasIsolation(dashboardId: string | undefined): boolean {
  const trpc = useHostTRPC();
  const { data } = useQuery(
    trpc.dashboards.isIsolated.queryOptions(
      { id: dashboardId ?? "" },
      { enabled: !!dashboardId, staleTime: 60_000 },
    ),
  );
  return data ?? false;
}

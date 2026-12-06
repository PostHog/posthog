import { hostClient } from "@posthog/ui/features/canvas/hostClient";
import { keepPreviousData, useQuery } from "@tanstack/react-query";

export const TOP_EVENTS_HOGQL =
  "SELECT event, count() AS c FROM events WHERE timestamp > now() - INTERVAL 30 DAY GROUP BY event ORDER BY c DESC LIMIT 300";

// Property definitions hold no event count, so the shortest names come first. That keeps common
// properties such as $os and $browser inside the limit of 200.
export const TOP_EVENT_PROPERTIES_HOGQL =
  "SELECT name FROM system.property_definitions WHERE type = 'event' ORDER BY length(name), name LIMIT 200";

export function useTopValues(hogql: string) {
  return useQuery({
    queryKey: ["canvas-block-hogql", hogql],
    queryFn: async (): Promise<string[]> => {
      const result = await hostClient().canvasData.query.mutate({ hogql });
      return (result.results as unknown[][]).map((row) => String(row[0]));
    },
    staleTime: 10 * 60_000,
    retry: false,
  });
}

export function useSavedInsights(search: string) {
  return useQuery({
    queryKey: ["canvas-block-saved-insights", search],
    queryFn: () => hostClient().canvasData.savedInsights.query({ search }),
    placeholderData: keepPreviousData,
    staleTime: 60_000,
    retry: false,
  });
}

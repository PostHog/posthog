import {
  Badge,
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from "@posthog/quill";
import { useCanvasIsolation } from "@posthog/ui/features/canvas/hooks/useCanvasIsolation";

export function CanvasIsolationBadge({
  dashboardId,
}: {
  dashboardId: string | undefined;
}) {
  const isolated = useCanvasIsolation(dashboardId);
  if (!isolated) {
    return null;
  }
  return (
    <TooltipProvider delay={0}>
      <Tooltip>
        <TooltipTrigger
          render={
            <Badge variant="warning" tabIndex={0}>
              Limited
            </Badge>
          }
        />
        <TooltipContent>
          <span className="block max-w-sm">
            Your data access differs from that of the people who wrote this
            canvas, so it can't share data with others for you. Shared boards,
            captured events, actions and agent requests won't work. It still
            shows your own data.
          </span>
        </TooltipContent>
      </Tooltip>
    </TooltipProvider>
  );
}

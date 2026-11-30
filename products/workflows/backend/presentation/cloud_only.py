from posthog.permissions import CloudOnlyPermission


class WorkflowsCloudOnly(CloudOnlyPermission):
    message = "Workflows is only available on PostHog Cloud."

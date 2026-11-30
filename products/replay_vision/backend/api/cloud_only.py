from posthog.permissions import CloudOnlyPermission


class ReplayVisionCloudOnly(CloudOnlyPermission):
    """Refuse every replay vision request on a self-hosted install.

    A scan needs the AI gateway and the recording rasterizer worker, and self-hosted installs run
    neither, so a scanner created there would never produce an observation. The check matches
    `isHobby` in the frontend's preflightLogic, which hides the product on the same installs.
    """

    message = "Replay vision is only available on PostHog Cloud."

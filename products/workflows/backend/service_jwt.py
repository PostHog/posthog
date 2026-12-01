from posthog.jwt import PosthogJwtAudience
from posthog.scoped_service_jwt import ScopedServiceJwtPurpose

TASKS_CREATE_PURPOSE = ScopedServiceJwtPurpose(
    audience=PosthogJwtAudience.TASKS_CREATE,
    settings_name="TASKS_CREATE_JWT_SECRETS",
)

WORKFLOW_SCOUT_RUN_PURPOSE = ScopedServiceJwtPurpose(
    audience=PosthogJwtAudience.WORKFLOW_SCOUT_RUN,
    settings_name="WORKFLOW_SCOUT_RUN_JWT_SECRETS",
)

WORKFLOW_CLASSIFY_PURPOSE = ScopedServiceJwtPurpose(
    audience=PosthogJwtAudience.WORKFLOW_CLASSIFY,
    settings_name="WORKFLOW_CLASSIFY_JWT_SECRETS",
)

WORKFLOW_VISION_REQUEST_PURPOSE = ScopedServiceJwtPurpose(
    audience=PosthogJwtAudience.WORKFLOW_VISION_REQUEST,
    settings_name="WORKFLOW_VISION_REQUEST_JWT_SECRETS",
)

WORKFLOW_ADD_TO_STATIC_COHORT_PURPOSE = ScopedServiceJwtPurpose(
    audience=PosthogJwtAudience.WORKFLOW_ADD_TO_STATIC_COHORT,
    settings_name="WORKFLOW_ADD_TO_STATIC_COHORT_JWT_SECRETS",
)

WORKFLOW_MESSAGE_OPT_OUT_PURPOSE = ScopedServiceJwtPurpose(
    audience=PosthogJwtAudience.WORKFLOW_MESSAGE_OPT_OUT,
    settings_name="WORKFLOW_MESSAGE_OPT_OUT_JWT_SECRETS",
)

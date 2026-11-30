from posthog.scope_docs import ScopeDoc

SCOPE_DOCS = (
    ScopeDoc(
        object="wizard_run",
        name="Wizard run",
        plural="Wizard runs",
        description="Local and cloud runs of the setup agent in this project.",
        group="Setup & data management",
        actions=("read",),
    ),
)

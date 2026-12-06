"""Which products a project uses, as far as its Wrapped is concerned."""

from posthog.models import Team
from posthog.models.product_intent.product_intent import ACTIVATION_CHECK_PRODUCT_KEYS, ProductIntent
from posthog.schema_enums import ProductKey

WRAPPED_PRODUCTS = (
    ProductKey.WEB_ANALYTICS,
    ProductKey.PRODUCT_ANALYTICS,
    ProductKey.FEATURE_FLAGS,
    ProductKey.ERROR_TRACKING,
    ProductKey.SESSION_REPLAY,
    ProductKey.LLM_ANALYTICS,
)


def products_in_use(team: Team) -> list[str]:
    """A product with an activation check counts once the project activated it. Any other product counts when the
    project has an intent for it. A capture setting the project turned on counts as well, because a project that
    set a product up before intents existed has no intent row."""
    used: set[str] = set()
    intents = ProductIntent.objects.filter(team__project_id=team.project_id).values_list("product_type", "activated_at")
    for product, activated_at in intents:
        if product not in ACTIVATION_CHECK_PRODUCT_KEYS or activated_at is not None:
            used.add(product)
    if team.session_recording_opt_in:
        used.add(ProductKey.SESSION_REPLAY)
    if team.autocapture_exceptions_opt_in:
        used.add(ProductKey.ERROR_TRACKING)
    return [product for product in WRAPPED_PRODUCTS if product in used]


def products_in_use_by(team_id: int) -> list[str]:
    return products_in_use(Team.objects.get(id=team_id))

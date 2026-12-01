"""The base the scanner viewset's action mixins type-check against."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from rest_framework import viewsets

    from posthog.api.routing import TeamAndOrgViewSetMixin

    from products.access_control.backend.presentation.access_control import AccessControlViewSetMixin

    class ScannerViewSetBase(TeamAndOrgViewSetMixin, AccessControlViewSetMixin, viewsets.ModelViewSet):
        pass

else:
    # Plain object at runtime, so the mixins add only their own actions to the viewset's MRO.
    ScannerViewSetBase = object

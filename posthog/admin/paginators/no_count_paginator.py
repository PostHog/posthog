from django.core.paginator import Paginator


class NoCountPaginator(Paginator):
    @property
    def count(self):  # ty: ignore[incompatible-property-override]
        return 999999

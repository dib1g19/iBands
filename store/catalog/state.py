from dataclasses import dataclass, replace
from urllib.parse import urlencode
from unicodedata import normalize
import re

from django.http import Http404
from django.utils.translation import gettext_lazy as _

SORTS = {
    "": _("По подразбиране"),
    "newest": _("Най-нови"),
    "price-asc": _("Цена: ниска към висока"),
    "price-desc": _("Цена: висока към ниска"),
}
FACETS = ("category", "color", "device", "size")


def valid_query(query):
    return (
        len(query) <= 100 and len(re.findall(r"[^\W_]+", query)) <= 12
        and not any(ord(char) < 32 for char in query)
    )


def positive_int(value):
    if not re.fullmatch(r"[0-9]{1,10}", value) or not 0 < int(value) <= 2_147_483_647:
        raise Http404
    return int(value)


@dataclass(frozen=True)
class CatalogState:
    q: str = ""
    category: tuple = ()
    color: tuple = ()
    device: tuple = ()
    size: tuple = ()
    sort: str = ""
    page: int = 1

    @classmethod
    def parse(cls, params):
        def single(name, default=""):
            values = params.getlist(name)
            if len(values) > 1:
                raise Http404
            return values[0] if values else default

        query = " ".join(normalize("NFC", single("q")).split())
        sort = single("sort")
        if not valid_query(query) or sort not in SORTS:
            raise Http404
        facets = {}
        for name in FACETS:
            values = params.getlist(name)
            if len(values) > 24:
                raise Http404
            facets[name] = tuple(sorted({positive_int(value) for value in values}))
        return cls(query, **facets, sort=sort,
                   page=positive_int(single("page", "1")))

    @property
    def filtered(self):
        return any(getattr(self, key) for key in FACETS)

    def params(self):
        if self.q:
            yield "q", self.q
        for key in FACETS:
            for value in getattr(self, key):
                yield key, value
        if self.sort:
            yield "sort", self.sort
        if self.page > 1:
            yield "page", self.page

    def url(self, path, **changes):
        state = replace(self, **changes) if changes else self
        query = urlencode(tuple(state.params()))
        return f"{path}?{query}" if query else path

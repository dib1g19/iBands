from collections import defaultdict

from django.db.models import Q
from django.urls import reverse

from store.models import Category, CategoryLink


class Taxonomy:
    def __init__(self, *, preview_category=None):
        visible = Q(status="published")
        branch = []
        while preview_category is not None:
            branch.append(preview_category.pk)
            preview_category = preview_category.parent
        preview = tuple(reversed(branch))
        visible |= Q(pk__in=preview)
        categories = Category.objects.filter(visible).defer(
            "description", "meta_title", "meta_description",
        ).order_by("sku", "pk")
        self.categories = {category.pk: category for category in categories}
        self.physical = defaultdict(list)
        self.paths = {}
        self.ancestors = {}
        self.by_path = {}

        for category in self.categories.values():
            self.physical[category.parent_id].append(category.pk)
        self._collect_paths(None, (), preview)
        self.children = {key: list(ids) for key, ids in self.physical.items()}
        for parent, child in CategoryLink.objects.order_by("pk").values_list("parent_id", "child_id"):
            if parent in self.paths and child in self.paths and parent not in self.descendants(child):
                children = self.children.setdefault(parent, [])
                if child not in children:
                    children.append(child)

    def _collect_paths(self, parent, ancestors, preview):
        siblings = self.physical[parent]
        if len(preview) > len(ancestors) and preview[:len(ancestors)] == ancestors:
            preferred = preview[len(ancestors)]
            siblings = [preferred, *(pk for pk in siblings if pk != preferred)]
        slugs = set()
        for pk in siblings:
            category = self.categories[pk]
            if not category.slug or category.slug in slugs or (parent and category.slug == "all"):
                continue
            slugs.add(category.slug)
            branch = (*ancestors, pk)
            path = "/".join(self.categories[item].slug for item in branch)
            self.paths[pk] = path
            self.by_path[path] = category
            self.ancestors[pk] = branch
            self._collect_paths(pk, branch, preview)

    def descendants(self, *roots):
        found = set()
        pending = list(roots)
        while pending:
            pk = pending.pop()
            if pk in self.paths and pk not in found:
                found.add(pk)
                pending.extend(self.children.get(pk, ()))
        return found

    def menu(self, parent=None):
        entries = []
        for pk in self.children.get(parent, ()):
            if pk in self.paths:
                category = self.categories[pk]
                entries.append({
                    "id": pk, "slug": category.slug, "title": category.title,
                    "url": reverse("store:category", args=[self.paths[pk]]),
                    "children": self.menu(pk),
                })
        return entries

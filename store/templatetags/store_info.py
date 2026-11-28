from django import template

from store.location import STORE_HOURS

register = template.Library()


@register.simple_tag
def store_hours():
    return STORE_HOURS

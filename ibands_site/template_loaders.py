from django.template.loaders.app_directories import Loader as AppDirectoriesLoader

# Jazzmin prints these two tags itself, with type="image/png".
_JAZZMIN_PNG = (
    '<link rel="shortcut icon" href="{% static jazzmin_settings.site_icon %}" type="image/png">\n'
    '    <link rel="icon" href="{% static jazzmin_settings.site_icon %}" sizes="32x32" type="image/png">'
)

# Indigo on the live admin, teal on the local admin. Each file swaps one fill in dark mode.
_ADMIN_ICON = """{% if debug %}
    <link rel="icon" href="{% static 'assets/favicons/admin-icon-local.svg' %}?v=3" type="image/svg+xml">
    {% else %}
    <link rel="icon" href="{% static 'assets/favicons/admin-icon.svg' %}?v=3" type="image/svg+xml">
    {% endif %}"""


def swap_jazzmin_favicon(template_name, contents):
    if template_name not in {"admin/base.html", "registration/base.html"}:
        return contents
    if _JAZZMIN_PNG not in contents:
        return contents
    return contents.replace(_JAZZMIN_PNG, _ADMIN_ICON, 1)


class Loader(AppDirectoriesLoader):
    def get_contents(self, origin):
        return swap_jazzmin_favicon(origin.template_name, super().get_contents(origin))

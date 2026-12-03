from pathlib import Path

from django.template.loader import get_template
from django.test import SimpleTestCase

from ibands_site.template_loaders import swap_jazzmin_favicon

FAVICONS = Path(__file__).resolve().parents[1] / "static" / "assets" / "favicons"


class AdminFaviconTests(SimpleTestCase):
    def test_admin_pages_use_the_indigo_and_teal_icons(self):
        for name in ("admin/base.html", "registration/base.html"):
            source = get_template(name).template.source
            self.assertIn("assets/favicons/admin-icon.svg", source)
            self.assertIn("assets/favicons/admin-icon-local.svg", source)
            self.assertNotIn("jazzmin_settings.site_icon", source)

    def test_light_mode_shows_the_darker_color(self):
        pairs = {
            "favicon-local.svg": ("#431407", "#fed7aa"),
            "admin-icon.svg": ("#1e1b4b", "#c7d2fe"),
            "admin-icon-local.svg": ("#042f2e", "#99f6e4"),
        }
        for name, (light_mode, dark_mode) in pairs.items():
            text = (FAVICONS / name).read_text()
            drawing, _, _ = text.partition("</style>")
            self.assertIn(f'path[fill="{light_mode}"] {{ fill: {dark_mode}', drawing)
            self.assertIn(f'fill="{light_mode}"', text[len(drawing):])
            self.assertNotIn(f'fill="{dark_mode}"', text[len(drawing):])

    def test_other_templates_are_left_alone(self):
        self.assertEqual(swap_jazzmin_favicon("admin/index.html", "leave me"), "leave me")
        get_template("base.html")

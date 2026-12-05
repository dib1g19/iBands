import re

from django import template

register = template.Library()


@register.filter
def contrast_text(hex_color):
    if not isinstance(hex_color, str) or not re.fullmatch(r"#?(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})", hex_color):
        return "#111"

    value = hex_color.removeprefix("#")
    if len(value) == 3:
        value = "".join(channel * 2 for channel in value)

    channels = [int(value[index:index + 2], 16) / 255 for index in (0, 2, 4)]
    red, green, blue = [
        channel / 12.92 if channel <= 0.04045 else ((channel + 0.055) / 1.055) ** 2.4
        for channel in channels
    ]
    luminance = 0.2126 * red + 0.7152 * green + 0.0722 * blue
    contrast_with_black = (luminance + 0.05) / 0.05
    contrast_with_white = 1.05 / (luminance + 0.05)
    return "#000" if contrast_with_black >= contrast_with_white else "#fff"

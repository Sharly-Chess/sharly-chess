import re

_SPECIAL_CHARACTER = re.compile(r'["\\<>&\x00-\x1f]')


def css_string(value: str) -> str:
    """``value`` as a double-quoted CSS string, which a <style> element can
    hold."""
    escaped = _SPECIAL_CHARACTER.sub(lambda match: f'\\{ord(match.group()):06x}', value)
    return f'"{escaped}"'

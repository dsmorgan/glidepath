"""Bookmarklet sources and their built ``javascript:`` URLs (#128).

Each bookmarklet is a readable script in ``static/bookmarklets/<name>.js``.
``manage.py build_bookmarklets`` turns it into a ``javascript:`` URL in
``static/bookmarklets/built/<name>.txt``; both are committed, and
``test_bookmarklets`` fails when a built file doesn't match its source.

The build is deliberately simple and reproducible: it drops blank lines and
whole-line ``//`` comments, strips each line's indentation, then
percent-encodes ``%`` and the line breaks. A browser percent-decodes a
``javascript:`` URL before running it, so the line breaks come back and
automatic semicolon insertion and trailing comments behave as in the source.

A source must be one immediately invoked function (so the URL evaluates to
``undefined`` and the browser stays on the page), may not use template
literals or line continuations (indentation stripping would change them),
and may use the placeholders only as whole double-quoted strings, such as
``var T="__GLIDEPATH_TOKEN__"``. ``render()`` fills them in with
JavaScript-string escaping.
"""

from functools import lru_cache
from pathlib import Path

from django.utils.html import escapejs

SOURCE_DIR = Path(__file__).resolve().parent / 'static' / 'bookmarklets'
BUILT_DIR = SOURCE_DIR / 'built'

TOKEN = '__GLIDEPATH_TOKEN__'
SUBMIT_URL = '__GLIDEPATH_SUBMIT_URL__'
PLACEHOLDERS = (TOKEN, SUBMIT_URL)


class BookmarkletSourceError(ValueError):
    pass


def names():
    return sorted(p.stem for p in SOURCE_DIR.glob('*.js'))


def source_path(name):
    return SOURCE_DIR / f'{name}.js'


def built_path(name):
    return BUILT_DIR / f'{name}.txt'


def build(source: str) -> str:
    """Return the ``javascript:`` URL for a bookmarklet source."""
    if '`' in source:
        raise BookmarkletSourceError('template literals are not supported')
    lines = []
    for line in source.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith('//'):
            continue
        if stripped.endswith('\\'):
            raise BookmarkletSourceError('line continuations are not supported')
        lines.append(stripped)
    code = '\n'.join(lines)
    if not (code.startswith('(function') and code.endswith('})();')):
        raise BookmarkletSourceError('a bookmarklet must be one (function () {...})();')
    for placeholder in PLACEHOLDERS:
        if code.count(placeholder) != code.count(f'"{placeholder}"'):
            raise BookmarkletSourceError(f'{placeholder} must be a whole double-quoted string')
    return 'javascript:' + code.replace('%', '%25').replace('\n', '%0A')


@lru_cache(maxsize=None)
def built(name: str) -> str:
    """The committed ``javascript:`` URL for a bookmarklet."""
    return built_path(name).read_text(encoding='utf-8').rstrip('\n')


def render(name: str, **values) -> str:
    """The bookmarklet with its placeholders filled in.

    ``values`` maps ``token`` and ``submit_url`` to text. Each value is
    escaped for a JavaScript string (``escapejs``) and its ``%`` encoded, so
    the browser's percent-decoding gives back the value itself.
    """
    code = built(name)
    for placeholder, key in ((TOKEN, 'token'), (SUBMIT_URL, 'submit_url')):
        if placeholder not in code:
            continue
        value = values.get(key)
        if not value:
            raise ValueError(f'bookmarklet {name} needs {key}')
        code = code.replace(placeholder, str(escapejs(value)).replace('%', '%25'))
    return code

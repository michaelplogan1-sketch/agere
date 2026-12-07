"""Sentence boundaries for verbatim clinical source excerpts."""
import re


# A title followed by a name or a common chart abbreviation does not end
# the clinical statement. Keep line breaks as hard evidence boundaries.
_END = (r'(?<=[.!?])(?<!\b[Dd]r\.)(?<!\b[Mm][rs]\.)(?<!\b[Mm]rs\.)'
        r'(?<!\b[Pp]rof\.)(?<!\b[Aa]pprox\.)(?<!\b[Nn]o\.)[^\S\n]+')
_ANY = re.compile(_END + r'|\n+')
_UPPER = re.compile(_END + r'(?=[A-Z0-9])|\n+')


def split(text, *, uppercase_start=False):
    expression = _UPPER if uppercase_start else _ANY
    return [part.strip() for part in expression.split(text) if part.strip()]

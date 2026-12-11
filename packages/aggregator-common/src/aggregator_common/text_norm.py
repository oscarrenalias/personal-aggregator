import re
import unicodedata


def normalize_entity(s: str) -> str:
    """Normalize an entity string for overlap comparison."""
    # Unicode NFKC normalization
    s = unicodedata.normalize("NFKC", s)
    # Casefold (aggressive lowercasing)
    s = s.casefold()
    # Collapse internal whitespace
    s = re.sub(r"\s+", " ", s)
    # Strip leading/trailing punctuation (Unicode category P*) and whitespace
    s = s.strip()
    while s and (unicodedata.category(s[0]).startswith("P") or s[0].isspace()):
        s = s[1:].strip()
    while s and (unicodedata.category(s[-1]).startswith("P") or s[-1].isspace()):
        s = s[:-1].strip()
    # Remove a leading 'the '
    if s.startswith("the "):
        s = s[4:]
    return s


_PUNCT_RE = re.compile(r"[^\w\s]", re.UNICODE)


def normalize_title_tokens(title: str) -> frozenset[str]:
    """Tokenise a title: NFKD, lowercase, punctuation to spaces, split."""
    normalized = unicodedata.normalize("NFKD", title)
    lowered = normalized.lower()
    stripped = _PUNCT_RE.sub(" ", lowered)
    return frozenset(t for t in stripped.split() if t)

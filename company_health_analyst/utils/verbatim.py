"""Verbatim grounding helpers.

Every value an LLM extracts into the company brief must be backed by a quote that appears
word for word in the source text. These helpers make that check robust to the cosmetic
differences word processors introduce (smart quotes, en/em dashes, non-breaking spaces,
zero-width characters, full-width glyphs) while still refusing partial words and partial
numbers, so ``2,000`` never matches inside ``2,000,000``.
"""

import re
import unicodedata

_CHAR_FOLDS: dict[int, str] = {
    ord("\u2018"): "'",
    ord("\u2019"): "'",
    ord("\u201a"): "'",
    ord("\u201b"): "'",
    ord("\u2032"): "'",
    ord("\u201c"): '"',
    ord("\u201d"): '"',
    ord("\u201e"): '"',
    ord("\u201f"): '"',
    ord("\u2033"): '"',
    ord("\u00ab"): '"',
    ord("\u00bb"): '"',
    ord("\u2010"): "-",
    ord("\u2011"): "-",
    ord("\u2012"): "-",
    ord("\u2013"): "-",
    ord("\u2014"): "-",
    ord("\u2015"): "-",
    ord("\u2212"): "-",
}
"""Typographic characters folded to their plain ASCII equivalents."""

_ZERO_WIDTH = re.compile("[\u200b\u200c\u200d\u2060\ufeff\u00ad]")
_WHITESPACE = re.compile(r"\s+")

# A match must not continue a word or a number on either side. The extra lookarounds stop
# "2,000" matching the start of "2,000,000" and "24" matching the start of "24.5".
_LEFT_BOUNDARY = r"(?<![\w])(?<![\d][.,])"
_RIGHT_BOUNDARY = r"(?![\w])(?![.,][\d])"


def normalise(text: str) -> str:
    """Normalises text for verbatim comparison.

    Applies NFKC, folds smart quotes and dashes to ASCII, strips zero-width characters,
    lower-cases, and collapses all whitespace runs to a single space.

    Args:
        text: Raw text from a document, user message, or model output.

    Returns:
        The normalised text.
    """
    folded = unicodedata.normalize("NFKC", text).translate(_CHAR_FOLDS)
    folded = _ZERO_WIDTH.sub("", folded)
    return _WHITESPACE.sub(" ", folded).strip().lower()


def contains_whole_words(haystack: str, needle: str) -> bool:
    """Checks that ``needle`` occurs in ``haystack`` on word and number boundaries.

    Both arguments are expected to be already normalised with :func:`normalise`.

    Args:
        haystack: Normalised source text.
        needle: Normalised phrase to look for.

    Returns:
        True when the phrase occurs without extending a word or number on either side.
    """
    if not needle:
        return False
    left = _LEFT_BOUNDARY if needle[0].isalnum() else ""
    right = _RIGHT_BOUNDARY if needle[-1].isalnum() else ""
    pattern = f"{left}{re.escape(needle)}{right}"
    return re.search(pattern, haystack) is not None


def quote_is_in(text: str, quote: str) -> bool:
    """Checks whether ``quote`` appears verbatim in ``text``.

    Args:
        text: The source text the quote claims to come from.
        quote: The quote returned by a model as evidence.

    Returns:
        True when the normalised quote occurs in the normalised text on whole-word and
        whole-number boundaries; False for empty or whitespace-only quotes.
    """
    needle = normalise(quote)
    if not needle:
        return False
    return contains_whole_words(normalise(text), needle)

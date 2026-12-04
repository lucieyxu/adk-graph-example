"""Unit tests for verbatim quote grounding helpers."""

import pytest

from company_health_analyst.utils.verbatim import contains_whole_words, normalise, quote_is_in

SOURCE = (
    "XYZ Global Technologies Inc. reported revenue of $2,000,000 for FY2025 across the "
    "\u201cEMEA\u201d region \u2014 its largest market. Operating\u00a0margin was 24%."
)


class TestNormalise:
    def test_folds_smart_quotes_and_dashes(self) -> None:
        assert normalise("\u201cEMEA\u201d \u2014 \u2018ok\u2019 \u2013 x") == "\"emea\" - 'ok' - x"

    def test_strips_zero_width_characters(self) -> None:
        assert normalise("X\u200bY\u200cZ\u200d\ufeff") == "xyz"

    def test_collapses_whitespace_including_nbsp(self) -> None:
        assert normalise("  a\u00a0\u00a0b\n\tc  ") == "a b c"

    def test_applies_nfkc(self) -> None:
        assert normalise("\uff21\uff22\uff23") == "abc"  # full-width ABC

    def test_empty_input(self) -> None:
        assert normalise("") == ""


class TestContainsWholeWords:
    def test_matches_whole_phrase(self) -> None:
        assert contains_whole_words("the emea region", "emea")

    def test_rejects_partial_word(self) -> None:
        assert not contains_whole_words("the emeagroup region", "emea")

    def test_rejects_partial_number(self) -> None:
        assert not contains_whole_words("revenue 2,000,000 total", "2,000")

    def test_rejects_number_prefix_of_decimal(self) -> None:
        assert not contains_whole_words("margin 24.5%", "24")

    def test_allows_trailing_punctuation(self) -> None:
        assert contains_whole_words("margin was 24%.", "24%")

    def test_empty_needle_is_rejected(self) -> None:
        assert not contains_whole_words("anything", "")


class TestQuoteIsIn:
    @pytest.mark.parametrize(
        "quote",
        [
            "XYZ Global Technologies Inc.",
            '"EMEA" region - its largest market',
            "\u201cEMEA\u201d region \u2014 its largest market",
            "operating margin was 24%",
            "revenue of $2,000,000",
            "FY2025",
        ],
    )
    def test_accepts_verbatim_quotes(self, quote: str) -> None:
        assert quote_is_in(SOURCE, quote)

    @pytest.mark.parametrize(
        "quote",
        [
            "revenue of $2,000",
            "Global Tech",
            "FY202",
            "APAC region",
            "",
            "   ",
        ],
    )
    def test_rejects_non_verbatim_quotes(self, quote: str) -> None:
        assert not quote_is_in(SOURCE, quote)

    def test_partial_number_rejected(self) -> None:
        assert not quote_is_in("total 2,000,000 units", "2,000")
        assert quote_is_in("total 2,000 units", "2,000")

    def test_zero_width_in_source_still_matches(self) -> None:
        assert quote_is_in("Region: E\u200bMEA", "Region: EMEA")

    def test_case_insensitive(self) -> None:
        assert quote_is_in("Region: EMEA", "region: emea")

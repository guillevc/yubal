"""Tests for cookie conversion utilities."""

from pathlib import Path

from yubal.utils.cookies import (
    ESSENTIAL_COOKIES,
    REQUIRED_AUTH_COOKIES,
    build_cookie_header,
    cookies_to_ytmusic_auth,
    filter_essential_cookies,
    generate_sapisidhash,
    get_sapisid,
    is_authenticated_cookies,
    parse_netscape_cookies,
    validate_auth_cookies,
)


class TestParseNetscapeCookies:
    """Tests for parse_netscape_cookies."""

    def test_parses_valid_cookies(self, tmp_path: Path) -> None:
        """Should parse valid Netscape format cookies."""
        cookies_file = tmp_path / "cookies.txt"
        cookies_file.write_text(
            "# Netscape HTTP Cookie File\n"
            ".youtube.com\tTRUE\t/\tTRUE\t1735689600\tSID\tvalue1\n"
            ".youtube.com\tTRUE\t/\tTRUE\t1735689600\tHSID\tvalue2\n"
        )

        result = parse_netscape_cookies(cookies_file)

        assert result == {"SID": "value1", "HSID": "value2"}

    def test_skips_comments(self, tmp_path: Path) -> None:
        """Should skip comment lines."""
        cookies_file = tmp_path / "cookies.txt"
        cookies_file.write_text(
            "# This is a comment\n"
            "# Another comment\n"
            ".youtube.com\tTRUE\t/\tTRUE\t1735689600\tSID\tvalue1\n"
        )

        result = parse_netscape_cookies(cookies_file)

        assert result == {"SID": "value1"}

    def test_skips_cookies_of_other_sites(self, tmp_path: Path) -> None:
        """Should keep the YouTube value when another site has the same cookie."""
        cookies_file = tmp_path / "cookies.txt"
        cookies_file.write_text(
            ".google.com\tTRUE\t/\tTRUE\t1735689600\tSID\tgoogle1\n"
            ".youtube.com\tTRUE\t/\tTRUE\t1735689600\tSID\tyoutube\n"
            "music.youtube.com\tFALSE\t/\tTRUE\t1735689600\tHSID\tmusic\n"
            ".google.com\tTRUE\t/\tTRUE\t1735689600\tSID\tgoogle2\n"
            ".notyoutube.com\tTRUE\t/\tTRUE\t1735689600\tSID\tother\n"
        )

        result = parse_netscape_cookies(cookies_file)

        assert result == {"SID": "youtube", "HSID": "music"}

    def test_skips_empty_lines(self, tmp_path: Path) -> None:
        """Should skip empty lines."""
        cookies_file = tmp_path / "cookies.txt"
        cookies_file.write_text(
            "\n.youtube.com\tTRUE\t/\tTRUE\t1735689600\tSID\tvalue1\n\n"
        )

        result = parse_netscape_cookies(cookies_file)

        assert result == {"SID": "value1"}

    def test_returns_empty_for_missing_file(self, tmp_path: Path) -> None:
        """Should return empty dict for missing file."""
        cookies_file = tmp_path / "nonexistent.txt"

        result = parse_netscape_cookies(cookies_file)

        assert result == {}

    def test_skips_malformed_lines(self, tmp_path: Path) -> None:
        """Should skip lines with insufficient fields."""
        cookies_file = tmp_path / "cookies.txt"
        cookies_file.write_text(
            "malformed line\n.youtube.com\tTRUE\t/\tTRUE\t1735689600\tSID\tvalue1\n"
        )

        result = parse_netscape_cookies(cookies_file)

        assert result == {"SID": "value1"}


class TestFilterEssentialCookies:
    """Tests for filter_essential_cookies."""

    def test_keeps_essential_cookies(self) -> None:
        """Should keep only cookies in ESSENTIAL_COOKIES set."""
        cookies = {
            "__Secure-3PAPISID": "sapisid_value",
            "SID": "sid_value",
            "HSID": "hsid_value",
            "PREF": "tracking_pref",
            "VISITOR_PRIVACY_METADATA": "privacy_junk",
            "__Secure-YEC": "some_yec_value",
        }

        result = filter_essential_cookies(cookies)

        assert "__Secure-3PAPISID" in result
        assert "SID" in result
        assert "HSID" in result
        # Non-essential cookies should be filtered out
        assert "PREF" not in result
        assert "VISITOR_PRIVACY_METADATA" not in result
        assert "__Secure-YEC" not in result

    def test_returns_empty_for_no_essential_cookies(self) -> None:
        """Should return empty dict when no essential cookies present."""
        cookies = {
            "PREF": "tracking",
            "VISITOR_PRIVACY_METADATA": "privacy",
        }

        result = filter_essential_cookies(cookies)

        assert result == {}

    def test_essential_cookies_constant_contains_required(self) -> None:
        """ESSENTIAL_COOKIES should include all required auth cookies."""
        # These are the minimum required for ytmusicapi auth
        required = {"__Secure-3PAPISID", "SAPISID", "SID", "HSID", "SSID"}
        assert required.issubset(ESSENTIAL_COOKIES)


class TestValidateAuthCookies:
    """Tests for validate_auth_cookies."""

    def test_valid_with_all_required_cookies(self) -> None:
        """Should return valid when all required cookies present."""
        cookies = {
            "SID": "sid_value",
            "HSID": "hsid_value",
            "SSID": "ssid_value",
            "__Secure-3PAPISID": "sapisid_value",
        }

        is_valid, missing = validate_auth_cookies(cookies)

        assert is_valid is True
        assert missing == []

    def test_invalid_with_missing_required_cookies(self) -> None:
        """Should return invalid with list of missing cookies."""
        cookies = {
            "__Secure-3PAPISID": "sapisid_value",
            "SID": "sid_value",
            # Missing HSID and SSID
        }

        is_valid, missing = validate_auth_cookies(cookies)

        assert is_valid is False
        assert set(missing) == {"HSID", "SSID"}

    def test_required_auth_cookies_constant(self) -> None:
        """REQUIRED_AUTH_COOKIES should be subset of ESSENTIAL_COOKIES."""
        assert REQUIRED_AUTH_COOKIES.issubset(ESSENTIAL_COOKIES)


class TestBuildCookieHeader:
    """Tests for build_cookie_header."""

    def test_builds_header_from_cookies(self) -> None:
        """Should build cookie header string."""
        cookies = {"SID": "value1", "HSID": "value2"}

        result = build_cookie_header(cookies)

        assert "SID=value1" in result
        assert "HSID=value2" in result
        assert "; " in result

    def test_handles_empty_cookies(self) -> None:
        """Should return empty string for empty cookies."""
        result = build_cookie_header({})
        assert result == ""


class TestGetSapisid:
    """Tests for get_sapisid."""

    def test_returns_secure_3papisid(self) -> None:
        """Should prefer __Secure-3PAPISID."""
        cookies = {
            "__Secure-3PAPISID": "secure_value",
            "SAPISID": "old_value",
        }

        result = get_sapisid(cookies)

        assert result == "secure_value"

    def test_falls_back_to_sapisid(self) -> None:
        """Should fall back to SAPISID if __Secure-3PAPISID missing."""
        cookies = {"SAPISID": "old_value"}

        result = get_sapisid(cookies)

        assert result == "old_value"

    def test_returns_none_if_missing(self) -> None:
        """Should return None if no SAPISID cookie."""
        cookies = {"SID": "value"}

        result = get_sapisid(cookies)

        assert result is None


class TestGenerateSapisidhash:
    """Tests for generate_sapisidhash."""

    def test_generates_valid_format(self) -> None:
        """Should generate SAPISIDHASH in correct format."""
        result = generate_sapisidhash("test_sapisid")

        assert result.startswith("SAPISIDHASH ")
        parts = result.split(" ")[1].split("_")
        assert len(parts) == 2
        # Timestamp should be numeric
        assert parts[0].isdigit()
        # Hash should be hex
        assert all(c in "0123456789abcdef" for c in parts[1])


class TestCookiesToYtmusicAuth:
    """Tests for cookies_to_ytmusic_auth."""

    def test_returns_auth_dict_with_valid_cookies(self, tmp_path: Path) -> None:
        """Should return auth dict when cookies are valid."""
        cookies_file = tmp_path / "cookies.txt"
        cookies_file.write_text(
            ".youtube.com\tTRUE\t/\tTRUE\t1735689600\t__Secure-3PAPISID\ttest_sapisid\n"
            ".youtube.com\tTRUE\t/\tTRUE\t1735689600\tSID\ttest_sid\n"
        )

        result = cookies_to_ytmusic_auth(cookies_file)

        assert result is not None
        # Headers use lowercase keys to match ytmusicapi browser auth format
        assert "authorization" in result
        assert result["authorization"].startswith("SAPISIDHASH ")
        assert "cookie" in result
        assert "__Secure-3PAPISID=test_sapisid" in result["cookie"]
        assert result["x-origin"] == "https://music.youtube.com"

    def test_returns_none_for_missing_file(self, tmp_path: Path) -> None:
        """Should return None for missing cookies file."""
        cookies_file = tmp_path / "nonexistent.txt"

        result = cookies_to_ytmusic_auth(cookies_file)

        assert result is None

    def test_returns_none_without_sapisid(self, tmp_path: Path) -> None:
        """Should return None if no SAPISID cookie."""
        cookies_file = tmp_path / "cookies.txt"
        cookies_file.write_text(
            ".youtube.com\tTRUE\t/\tTRUE\t1735689600\tSID\ttest_sid\n"
        )

        result = cookies_to_ytmusic_auth(cookies_file)

        assert result is None


class TestIsAuthenticatedCookies:
    """Tests for is_authenticated_cookies."""

    def test_returns_true_with_sapisid(self, tmp_path: Path) -> None:
        """Should return True when SAPISID present."""
        cookies_file = tmp_path / "cookies.txt"
        cookies_file.write_text(
            ".youtube.com\tTRUE\t/\tTRUE\t1735689600\t__Secure-3PAPISID\tvalue\n"
        )

        result = is_authenticated_cookies(cookies_file)

        assert result is True

    def test_returns_false_without_sapisid(self, tmp_path: Path) -> None:
        """Should return False when SAPISID missing."""
        cookies_file = tmp_path / "cookies.txt"
        cookies_file.write_text(".youtube.com\tTRUE\t/\tTRUE\t1735689600\tSID\tvalue\n")

        result = is_authenticated_cookies(cookies_file)

        assert result is False

    def test_returns_false_for_missing_file(self, tmp_path: Path) -> None:
        """Should return False for missing file."""
        cookies_file = tmp_path / "nonexistent.txt"

        result = is_authenticated_cookies(cookies_file)

        assert result is False

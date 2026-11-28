"""Tests for consolidated Instagram URL utilities."""

from src.unfurl_processor.url_utils import (
    canonicalize_instagram_url,
    extract_instagram_id,
    get_cache_key,
    get_cache_ttl,
    is_instagram_login_url,
    is_instagram_share_url,
    is_instagram_static_asset_url,
    is_instagram_video_url,
    is_supported_instagram_url,
    validate_instagram_url,
)


class TestExtractInstagramId:
    """Tests for extract_instagram_id function."""

    def test_extract_post_id(self):
        """Test extracting ID from regular post URL."""
        url = "https://www.instagram.com/p/ABC123/"
        assert extract_instagram_id(url) == "ABC123"

    def test_extract_reel_id(self):
        """Test extracting ID from reel URL."""
        url = "https://instagram.com/reel/XYZ456/"
        assert extract_instagram_id(url) == "XYZ456"

    def test_extract_tv_id(self):
        """Test extracting ID from TV/IGTV URL."""
        url = "https://www.instagram.com/tv/DEF789/"
        assert extract_instagram_id(url) == "DEF789"

    def test_extract_id_no_trailing_slash(self):
        """Test extraction without trailing slash."""
        url = "https://www.instagram.com/p/ABC123"
        assert extract_instagram_id(url) == "ABC123"

    def test_extract_id_with_query_params(self):
        """Test extraction with query parameters."""
        url = "https://www.instagram.com/p/ABC123/?utm_source=ig_web"
        assert extract_instagram_id(url) == "ABC123"

    def test_extract_id_invalid_url(self):
        """Test extraction from invalid URL."""
        assert extract_instagram_id("not-a-url") is None
        assert extract_instagram_id("https://example.com/p/ABC123/") is None

    def test_extract_id_profile_url(self):
        """Test extraction from profile URL (should return None)."""
        url = "https://www.instagram.com/username/"
        assert extract_instagram_id(url) is None


class TestCanonicalizeInstagramUrl:
    """Tests for canonicalize_instagram_url function."""

    def test_canonicalize_basic(self):
        """Test basic URL canonicalization."""
        url = "https://www.instagram.com/p/ABC123/"
        expected = "https://www.instagram.com/p/ABC123"
        assert canonicalize_instagram_url(url) == expected

    def test_canonicalize_removes_query(self):
        """Test removal of query parameters."""
        url = "https://www.instagram.com/p/ABC123/?utm_source=ig_web&foo=bar"
        expected = "https://www.instagram.com/p/ABC123"
        assert canonicalize_instagram_url(url) == expected

    def test_canonicalize_removes_fragment(self):
        """Test removal of URL fragment."""
        url = "https://www.instagram.com/p/ABC123/#comment-123"
        expected = "https://www.instagram.com/p/ABC123"
        assert canonicalize_instagram_url(url) == expected

    def test_canonicalize_adds_www(self):
        """Test adding www prefix for consistency."""
        url = "https://instagram.com/p/ABC123/"
        expected = "https://www.instagram.com/p/ABC123"
        assert canonicalize_instagram_url(url) == expected

    def test_canonicalize_normalizes_instagram_subdomain(self):
        """Instagram subdomains should normalize to the canonical host."""
        url = "https://m.instagram.com/p/ABC123/"
        expected = "https://www.instagram.com/p/ABC123"
        assert canonicalize_instagram_url(url) == expected

    def test_canonicalize_preserves_path(self):
        """Test preservation of path structure."""
        url = "https://www.instagram.com/reel/XYZ456/"
        expected = "https://www.instagram.com/reel/XYZ456"
        assert canonicalize_instagram_url(url) == expected

    def test_canonicalize_handles_http(self):
        """Test handling of HTTP URLs."""
        url = "http://www.instagram.com/p/ABC123/"
        expected = "http://www.instagram.com/p/ABC123"
        assert canonicalize_instagram_url(url) == expected

    def test_canonicalize_invalid_url(self):
        """Test canonicalization of invalid URL returns original."""
        url = "not-a-url"
        assert canonicalize_instagram_url(url) == url


class TestValidateInstagramUrl:
    """Tests for validate_instagram_url function."""

    def test_validate_post_url(self):
        """Test validation of post URL."""
        assert validate_instagram_url("https://www.instagram.com/p/ABC123/")
        assert validate_instagram_url("https://instagram.com/p/ABC123")
        assert validate_instagram_url("https://m.instagram.com/p/ABC123/")

    def test_validate_reel_url(self):
        """Test validation of reel URL."""
        assert validate_instagram_url("https://www.instagram.com/reel/XYZ456/")

    def test_validate_tv_url(self):
        """Test validation of TV/IGTV URL."""
        assert validate_instagram_url("https://www.instagram.com/tv/DEF789/")

    def test_validate_invalid_domain(self):
        """Test rejection of non-Instagram domains."""
        assert not validate_instagram_url("https://facebook.com/p/ABC123/")
        assert not validate_instagram_url("https://example.com/p/ABC123/")

    def test_validate_rejects_non_https_and_extra_segments(self):
        """Only direct HTTPS media URLs should be accepted."""
        assert not validate_instagram_url("http://www.instagram.com/p/ABC123/")
        assert not validate_instagram_url("https://www.instagram.com/p/ABC123/embed/")

    def test_validate_profile_url(self):
        """Test rejection of profile URLs."""
        assert not validate_instagram_url("https://www.instagram.com/username/")
        assert not validate_instagram_url("https://instagram.com/explore/")

    def test_validate_invalid_url(self):
        """Test rejection of invalid URLs."""
        assert not validate_instagram_url("not-a-url")
        assert not validate_instagram_url("")
        assert not validate_instagram_url(None)


class TestIsInstagramVideoUrl:
    """Tests for is_instagram_video_url function."""

    def test_reel_is_video(self):
        """Test that reel URLs are identified as videos."""
        assert is_instagram_video_url("https://www.instagram.com/reel/ABC123/")

    def test_tv_is_video(self):
        """Test that TV/IGTV URLs are identified as videos."""
        assert is_instagram_video_url("https://www.instagram.com/tv/ABC123/")

    def test_post_not_video(self):
        """Test that regular post URLs are not identified as videos."""
        assert not is_instagram_video_url("https://www.instagram.com/p/ABC123/")

    def test_empty_url(self):
        """Test handling of empty URL."""
        assert not is_instagram_video_url("")
        assert not is_instagram_video_url(None)


class TestIsInstagramLoginUrl:
    """Tests for is_instagram_login_url function."""

    def test_login_redirect_url(self):
        """Login wall URLs (bot detection redirect target) are detected."""
        url = (
            "https://www.instagram.com/accounts/login/"
            "?next=https%3A%2F%2Fwww.instagram.com%2Freel%2FABC123&is_from_rle"
        )
        assert is_instagram_login_url(url)

    def test_challenge_url(self):
        """Challenge/checkpoint URLs are detected."""
        assert is_instagram_login_url("https://www.instagram.com/challenge/")

    def test_post_url_not_login(self):
        """Regular media URLs are not flagged."""
        assert not is_instagram_login_url("https://www.instagram.com/p/ABC123/")
        assert not is_instagram_login_url("https://www.instagram.com/reel/XYZ456/")

    def test_non_instagram_login_not_flagged(self):
        """Login paths on other domains are ignored."""
        assert not is_instagram_login_url("https://example.com/accounts/login/")

    def test_invalid_input(self):
        """Invalid input is handled gracefully."""
        assert not is_instagram_login_url("")
        assert not is_instagram_login_url(None)


class TestIsInstagramStaticAssetUrl:
    """Tests for is_instagram_static_asset_url function."""

    def test_login_page_logo_rejected(self):
        """The Instagram logo served on the login page is a static asset."""
        url = "https://static.cdninstagram.com/rsrc.php/v4/yD/r/R0fBIMurK8v.png"
        assert is_instagram_static_asset_url(url)

    def test_favicon_rejected(self):
        """Instagram favicon under /static/ is a static asset."""
        url = (
            "https://www.instagram.com/static/images/ico/"
            "favicon-192.png/68d99ba29cc8.png"
        )
        assert is_instagram_static_asset_url(url)

    def test_real_post_media_allowed(self):
        """Real post media on scontent CDN is not a static asset."""
        url = (
            "https://scontent-iad3-1.cdninstagram.com/v/t51.2885-15/"
            "12345_n.jpg?stp=dst-jpg"
        )
        assert not is_instagram_static_asset_url(url)

    def test_fbcdn_media_allowed(self):
        """Video media on fbcdn is not a static asset."""
        url = "https://video-iad3-1.xx.fbcdn.net/v/t50.2886-16/video.mp4"
        assert not is_instagram_static_asset_url(url)

    def test_invalid_input(self):
        """Invalid input is handled gracefully."""
        assert not is_instagram_static_asset_url("")
        assert not is_instagram_static_asset_url(None)


class TestGetCacheKey:
    """Tests for get_cache_key function."""

    def test_cache_key_consistency(self):
        """Test that similar URLs produce same cache key."""
        urls = [
            "https://www.instagram.com/p/ABC123/",
            "https://instagram.com/p/ABC123",
            "https://www.instagram.com/p/ABC123/?utm_source=ig",
            "https://www.instagram.com/p/ABC123#comment",
        ]

        keys = [get_cache_key(url) for url in urls]
        # All should produce the same key
        assert len(set(keys)) == 1
        assert keys[0] == "https://www.instagram.com/p/ABC123"

    def test_cache_key_different_posts(self):
        """Test that different posts have different keys."""
        key1 = get_cache_key("https://www.instagram.com/p/ABC123/")
        key2 = get_cache_key("https://www.instagram.com/p/XYZ789/")
        assert key1 != key2


class TestGetCacheTtl:
    """Tests for get_cache_ttl function."""

    def test_default_ttl(self):
        """Test default TTL."""
        assert get_cache_ttl() == 86400  # 24 hours
        assert get_cache_ttl("default") == 86400

    def test_video_ttl(self):
        """Test video content TTL."""
        assert get_cache_ttl("video") == 86400

    def test_photo_ttl(self):
        """Test photo content TTL."""
        assert get_cache_ttl("photo") == 86400

    def test_unknown_type_ttl(self):
        """Test unknown content type returns default."""
        assert get_cache_ttl("unknown") == 86400


class TestIsInstagramShareUrl:
    """Tests for is_instagram_share_url function."""

    def test_bare_share_token(self):
        """The app's share sheet produces /share/<token> links."""
        assert is_instagram_share_url("https://www.instagram.com/share/BAgSp8mdRy")
        assert is_instagram_share_url("https://www.instagram.com/share/_saRaDsk9/")
        assert is_instagram_share_url("https://instagram.com/share/BAgSp8mdRy")

    def test_typed_share_token(self):
        """Share links may name the media type before the token."""
        assert is_instagram_share_url("https://www.instagram.com/share/reel/BAgSp8")
        assert is_instagram_share_url("https://www.instagram.com/share/p/BAgSp8/")
        assert is_instagram_share_url("https://www.instagram.com/share/tv/BAgSp8")

    def test_share_url_with_query_params(self):
        """Tracking parameters do not change what the link is."""
        assert is_instagram_share_url(
            "https://www.instagram.com/share/BAgSp8mdRy?igsh=abc123"
        )

    def test_direct_post_urls_are_not_share_urls(self):
        """Direct post URLs need no resolution."""
        assert not is_instagram_share_url("https://www.instagram.com/p/ABC123/")
        assert not is_instagram_share_url("https://www.instagram.com/reel/ABC123/")

    def test_rejects_incomplete_or_unknown_share_paths(self):
        """A share path needs a token and, if typed, a known media type."""
        assert not is_instagram_share_url("https://www.instagram.com/share/")
        assert not is_instagram_share_url("https://www.instagram.com/share/x/BAgSp8")
        assert not is_instagram_share_url("https://www.instagram.com/share/p/a/b")

    def test_rejects_other_hosts_and_schemes(self):
        """Only HTTPS Instagram hosts count."""
        assert not is_instagram_share_url("https://evil.com/share/BAgSp8mdRy")
        assert not is_instagram_share_url("https://instagram.com.evil.com/share/BAg")
        assert not is_instagram_share_url("http://www.instagram.com/share/BAgSp8mdRy")

    def test_rejects_invalid_input(self):
        """Non-URL input is never a share link."""
        assert not is_instagram_share_url("")
        assert not is_instagram_share_url("not-a-url")
        assert not is_instagram_share_url(None)


class TestIsSupportedInstagramUrl:
    """Tests for is_supported_instagram_url function."""

    def test_accepts_direct_and_share_urls(self):
        """Both shapes are unfurlable."""
        assert is_supported_instagram_url("https://www.instagram.com/p/ABC123/")
        assert is_supported_instagram_url("https://www.instagram.com/reel/ABC123")
        assert is_supported_instagram_url("https://www.instagram.com/share/BAgSp8mdRy")

    def test_rejects_everything_else(self):
        """Profiles, other sites and junk stay unsupported."""
        assert not is_supported_instagram_url("https://www.instagram.com/username/")
        assert not is_supported_instagram_url("https://www.google.com")
        assert not is_supported_instagram_url("")

    def test_share_url_is_not_a_valid_post_url(self):
        """Share links must be resolved before validate_instagram_url passes."""
        assert not validate_instagram_url("https://www.instagram.com/share/BAgSp8mdRy")
        assert extract_instagram_id("https://www.instagram.com/share/BAgSp8") is None

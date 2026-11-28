# Instagram URL Normalization and ID Extraction

This service uses a single utility module `src/unfurl_processor/url_utils.py` to ensure consistent handling of Instagram URLs across scrapers, handlers, and caching.

## Functions

- `extract_instagram_id(url: str) -> Optional[str]`
- `canonicalize_instagram_url(url: str) -> str`
- `validate_instagram_url(url: str) -> bool`
- `get_cache_key(url: str) -> str`
- `get_cache_ttl(content_type: str = "default") -> int`

## Canonicalization rules

- Enforce `www.instagram.com` host
- Remove query parameters and fragments
- Remove trailing slashes from paths (except root)

Example equivalents produce the same cache key:

```text
https://www.instagram.com/p/ABC123/
https://instagram.com/p/ABC123
https://www.instagram.com/p/ABC123/?utm_source=ig
https://www.instagram.com/p/ABC123#comment
=> https://www.instagram.com/p/ABC123
```

## Valid post URL patterns

- `https://www.instagram.com/p/<id>`
- `https://www.instagram.com/reel/<id>`
- `https://www.instagram.com/tv/<id>`

Non-post URLs (profiles, explore, etc.) are considered invalid for unfurling.

## Share links

The Instagram app's share sheet produces links whose token is not the post ID:

- `https://www.instagram.com/share/<token>`
- `https://www.instagram.com/share/reel/<token>`
- `https://www.instagram.com/share/p/<token>`

`is_instagram_share_url` recognises them and `is_supported_instagram_url` (post URL or share link) is what the event router filters on. The processor resolves a share link to its post URL by reading the redirect Instagram returns (`_resolve_share_url` in `handler_async.py`), then scrapes, dedups and caches under the canonical post URL. The unfurl is still sent to Slack keyed by the share link, because Slack matches on the URL as posted.

Instagram only redirects share links for mobile and crawler user agents; a desktop browser user agent gets a 200 page with no `Location` header.

## Tests

See `tests/test_url_utils.py` for coverage of IDs, canonicalization, validation, and cache keys.



"""
Async Instagram Unfurl Handler with Enhanced Performance and Slack Formatting.

Optimized for Docker-based Lambda with:
- Playwright-first scraping strategy
- Rich video unfurls with playability
- Concurrent processing
- Enhanced error handling
- Performance monitoring
"""

import asyncio
import importlib.util
import json
import os
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from urllib.parse import urljoin

import boto3
import httpx
import logfire
from aws_lambda_powertools import Logger
from aws_lambda_powertools.utilities.typing import LambdaContext
from botocore.exceptions import BotoCoreError, ClientError
from slack_sdk.errors import SlackApiError
from slack_sdk.web.async_client import AsyncWebClient

from observability import metrics as m

# Using AWS Lambda Powertools logger instead of src.logger
from .asset_manager import AssetManager
from .scrapers.manager import ScraperManager
from .slack_formatter import SlackFormatter
from .url_utils import (
    canonicalize_instagram_url,
    extract_instagram_id,
    get_cache_key,
    is_instagram_share_url,
    validate_instagram_url,
)

# Type aliases for better readability
SlackEvent = Dict[str, Any]
UnfurlData = Dict[str, Any]
UnfurlsDict = Dict[str, UnfurlData]

# A dedup claim older than this is stale. Matches the processor Lambda timeout
# (5 minutes), so a live invocation can never hold a claim this old.
DEDUP_WINDOW_SECONDS = 300

# Instagram redirects share links for mobile and crawler user agents but
# serves desktop browsers a 200 page with no Location header, so resolution
# uses a mobile agent first and a link-preview crawler agent as fallback.
SHARE_RESOLVE_USER_AGENTS = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 "
    "Safari/604.1",
    "facebookexternalhit/1.1 (+http://www.facebook.com/externalhit_uatext.php)",
)
SHARE_RESOLVE_MAX_HOPS = 3
SHARE_RESOLVE_TIMEOUT_SECONDS = 10.0

logger = Logger()
logfire_logger_configured = True  # configured in entrypoint

metrics = None
metrics_available = False


class AsyncUnfurlHandler:
    """High-performance async handler for Instagram unfurls."""

    def __init__(self):
        self.logger = logger
        self.scraper_manager = None
        self.slack_formatter = None
        self.secrets_cache = {}
        self.secrets_client = None
        self.dynamodb = None
        self.http_client = None
        self.deduplication_table = None
        # Lock tokens for dedup entries this invocation owns, keyed by cache key
        self._dedup_tokens: Dict[str, str] = {}
        self.asset_manager = None

        # Initialize on first use for better cold start performance

    async def _get_scraper_manager(self) -> ScraperManager:
        """Get or create scraper manager instance."""
        if self.scraper_manager is None:
            self.scraper_manager = ScraperManager()
            # ScraperManager initializes scrapers in constructor
            self.logger.info("✅ ScraperManager initialized")
        return self.scraper_manager

    def _get_slack_formatter(self) -> SlackFormatter:
        """Get or create Slack formatter instance."""
        if self.slack_formatter is None:
            self.slack_formatter = SlackFormatter()
        return self.slack_formatter

    def _get_secrets_client(self):
        """Get Secrets Manager client."""
        if self.secrets_client is None:
            self.secrets_client = boto3.client("secretsmanager")
        return self.secrets_client

    def _get_dynamodb_resource(self):
        """Get DynamoDB resource."""
        if self.dynamodb is None:
            try:
                self.dynamodb = boto3.resource("dynamodb")
            except Exception as e:
                # Handle missing AWS region or credentials in test environments
                logger.warning(
                    f"Failed to initialize DynamoDB resource: {e}. "
                    "Deduplication will be disabled."
                )
                self.dynamodb = None
        return self.dynamodb

    def _create_http_client(self) -> httpx.AsyncClient:
        http2_enabled = importlib.util.find_spec("h2") is not None
        if not http2_enabled:
            self.logger.warning(
                "HTTP/2 disabled for httpx client because 'h2' is not installed"
            )
        return httpx.AsyncClient(
            timeout=30.0,
            limits=httpx.Limits(max_keepalive_connections=5, max_connections=10),
            http2=http2_enabled,
        )

    async def _get_http_client(self) -> httpx.AsyncClient:
        """Get HTTP client for async operations."""
        if self.http_client is None:
            self.http_client = self._create_http_client()
        return self.http_client

    def _get_asset_manager(self) -> Optional[AssetManager]:
        """Create or reuse the AssetManager when bucket envs are configured."""

        if not os.environ.get("ASSETS_BUCKET_NAME"):
            return None

        if self.asset_manager is None:
            if self.http_client is None:
                self.http_client = self._create_http_client()

            self.asset_manager = AssetManager(http_client=self.http_client)

        return self.asset_manager

    async def _get_secret(self, secret_name: str) -> Dict[str, Any]:
        """Get secrets from Secrets Manager with caching."""
        if secret_name in self.secrets_cache:
            return self.secrets_cache[secret_name]

        try:
            secrets_client = self._get_secrets_client()
            response = secrets_client.get_secret_value(SecretId=secret_name)
            secret_data = json.loads(response["SecretString"])
            self.secrets_cache[secret_name] = secret_data
            return secret_data
        except Exception as e:
            self.logger.error(f"Failed to get secret {secret_name}: {e}")
            raise

    def _extract_instagram_id(self, url: str) -> Optional[str]:
        """Extract Instagram post ID from URL."""
        return extract_instagram_id(url)

    async def _get_cached_unfurl(self, url: str) -> Optional[Dict[str, Any]]:
        """Get cached unfurl data from DynamoDB."""
        try:
            dynamodb = self._get_dynamodb_resource()
            table = dynamodb.Table(
                os.environ.get("CACHE_TABLE_NAME", "instagram-unfurl-cache")
            )

            response = table.get_item(Key={"url": url})

            if "Item" in response:
                item = response["Item"]
                # Check if cache is still valid (24 hours)
                cache_time = datetime.fromisoformat(item["timestamp"])
                if (datetime.now(timezone.utc) - cache_time).total_seconds() < 86400:
                    return item["unfurl_data"]
                else:
                    self.logger.info(f"Cache expired for URL: {url}")

            return None
        except Exception as e:
            self.logger.warning(f"Cache lookup failed: {e}")
            return None

    async def _cache_unfurl(self, url: str, unfurl_data: Dict[str, Any]) -> None:
        """Cache unfurl data in DynamoDB."""
        try:
            dynamodb = self._get_dynamodb_resource()
            table = dynamodb.Table(
                os.environ.get("CACHE_TABLE_NAME", "instagram-unfurl-cache")
            )

            instagram_id = self._extract_instagram_id(url)
            if not instagram_id:
                return

            # Use canonical URL as cache key for consistency
            cache_key = get_cache_key(url)
            table.put_item(
                Item={
                    "url": cache_key,
                    "post_id": instagram_id,
                    "unfurl_data": unfurl_data,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "ttl": int(time.time()) + 86400,  # 24 hours TTL
                }
            )
            self.logger.info(f"Cached unfurl data for URL: {url}")
        except Exception as e:
            self.logger.warning(f"Failed to cache unfurl data: {e}")

    async def _fetch_instagram_data(self, url: str) -> Optional[Dict[str, Any]]:
        """
        Fetch Instagram data using enhanced async scraper system.

        Prioritizes Playwright for best results, with intelligent fallbacks.
        """
        start_time = time.time()

        try:
            scraper_manager = await self._get_scraper_manager()
            with logfire.span("scrape_instagram", url=url):
                result = await scraper_manager.scrape_instagram_data(url)

            fetch_time = time.time() - start_time

            # Optional Logfire metrics via centralized instruments
            m.instagram_fetch_time_ms.record(int(fetch_time * 1000))
            m.instagram_fetch_success.add(1 if result.success else 0)
            m.scraping_method.add(1)

            # Improved video detection logic
            has_video = False
            if result.data:
                has_video = (
                    bool(result.data.get("video_url"))
                    or bool(result.data.get("videos"))
                    or bool(result.data.get("is_video"))
                    or result.data.get("content_type") in ["video", "reel"]
                    or "/reel/" in url
                )

            self.logger.info(
                "Instagram data fetch completed",
                extra={
                    "url": url,
                    "success": result.success,
                    "method": result.method,
                    "fetch_time": fetch_time,
                    "has_video": has_video,
                    "video_url": (
                        result.data.get("video_url", "") if result.data else ""
                    ),
                    "is_fallback": result.data
                    and result.data.get("is_fallback", False),
                },
            )

            return result.data if result.success else None

        except Exception as e:
            self.logger.error(
                f"Failed to fetch Instagram data for {url}: {str(e)}", exc_info=True
            )
            logfire.metric_counter("instagram_fetch_errors").add(1)
            return None

    def _format_unfurl_data(
        self, data: Optional[Dict[str, Any]]
    ) -> Optional[Dict[str, Any]]:
        """Format Instagram data for enhanced Slack unfurl."""
        try:
            formatter = self._get_slack_formatter()
            return formatter.format_unfurl_data(data)
        except Exception as e:
            self.logger.error(f"Failed to format unfurl data: {str(e)}")
            return None

    async def _send_unfurl_to_slack(
        self,
        slack_client: AsyncWebClient,
        channel: str,
        ts: str,
        unfurl_id: str,
        unfurls: Dict[str, Dict[str, Any]],
    ) -> bool:
        """Send enhanced unfurl data to Slack."""
        try:
            response = await slack_client.chat_unfurl(
                channel=channel, ts=ts, unfurl_id=unfurl_id, unfurls=unfurls
            )

            if response["ok"]:
                self.logger.info(f"Successfully sent unfurl to Slack channel {channel}")
                m.slack_unfurl_success.add(1)
                return True
            else:
                self.logger.error(
                    f"Slack unfurl failed: {response.get('error', 'Unknown error')}"
                )
                m.slack_unfurl_errors.add(1)
                return False

        except SlackApiError as e:
            self.logger.error(f"Slack API error: {e.response['error']}")
            m.slack_api_errors.add(1)
            return False
        except Exception as e:
            self.logger.error(f"Unexpected error sending unfurl: {str(e)}")
            m.slack_unfurl_errors.add(1)
            return False

    def _canonicalize_instagram_url(self, url: str) -> str:
        """Return the canonical Instagram URL."""
        return canonicalize_instagram_url(url)

    async def _resolve_share_url(self, url: str) -> Optional[str]:
        """
        Resolve an Instagram share link to the post URL it redirects to.

        Share links (instagram.com/share/<token>) carry an opaque token, not
        the post ID. Instagram answers them with a redirect to the real
        /p/, /reel/ or /tv/ URL, but only for some user agents, so each one
        is tried in turn. Redirects are followed by hand so that only
        Instagram post URLs are ever accepted as the result.

        Returns:
            The post URL, or None if the link could not be resolved
        """
        client = await self._get_http_client()

        for user_agent in SHARE_RESOLVE_USER_AGENTS:
            current_url = url
            try:
                for _ in range(SHARE_RESOLVE_MAX_HOPS):
                    response = await client.get(
                        current_url,
                        headers={"User-Agent": user_agent, "Accept": "text/html"},
                        follow_redirects=False,
                        timeout=SHARE_RESOLVE_TIMEOUT_SECONDS,
                    )
                    location = response.headers.get("location")
                    if not response.is_redirect or not location:
                        break

                    target_url = urljoin(current_url, location)
                    if validate_instagram_url(target_url):
                        return target_url

                    # Only keep following hops that stay on a share link
                    # (e.g. a host or trailing-slash normalisation).
                    if not is_instagram_share_url(target_url):
                        break
                    current_url = target_url
            except httpx.HTTPError as e:
                self.logger.warning(f"Share link request failed for {url}: {str(e)}")

        self.logger.warning(f"Could not resolve Instagram share link: {url}")
        m.share_links_unresolved.add(1)
        return None

    async def _resolve_share_links(self, links: List[Dict[str, str]]) -> Dict[str, str]:
        """Map each share link in the event to the post URL it points at."""
        share_urls = []
        for link in links:
            if not isinstance(link, dict):
                continue

            url = link.get("url", "")
            if is_instagram_share_url(url) and url not in share_urls:
                share_urls.append(url)

        if not share_urls:
            return {}

        resolved = await asyncio.gather(
            *(self._resolve_share_url(url) for url in share_urls)
        )
        return {
            share_url: post_url
            for share_url, post_url in zip(share_urls, resolved)
            if post_url
        }

    def _extract_instagram_links(
        self,
        links: List[Dict[str, str]],
        resolved_share_urls: Optional[Dict[str, str]] = None,
    ) -> List[Dict[str, str]]:
        """
        Extract and validate Instagram links from Slack event.

        ``resolved_share_urls`` maps share links to their post URLs. The share
        link stays as ``original_url`` because Slack matches unfurls against
        the URL exactly as it appears in the message.
        """
        resolved_share_urls = resolved_share_urls or {}
        instagram_links = []
        seen_urls = set()
        for link in links:
            if not isinstance(link, dict):
                continue

            url = link.get("url", "")
            post_url = resolved_share_urls.get(url, url)
            if not validate_instagram_url(post_url):
                continue

            canonical_url = self._canonicalize_instagram_url(post_url)
            if canonical_url in seen_urls:
                continue

            seen_urls.add(canonical_url)
            instagram_links.append(
                {"original_url": url, "canonical_url": canonical_url}
            )

        return instagram_links

    def _get_deduplication_table(self):
        """Get DynamoDB deduplication table."""
        if self.deduplication_table is None:
            dynamodb_resource = self._get_dynamodb_resource()
            if dynamodb_resource is None:
                return None
            self.deduplication_table = dynamodb_resource.Table(
                os.environ.get("DEDUPLICATION_TABLE_NAME", "unfurl-deduplication-dev")
            )
        return self.deduplication_table

    def _is_url_being_processed(self, url: str) -> bool:
        """Claim ``url`` in the deduplication table.

        Returns True when another invocation holds a live claim (skip the URL).
        Returns False when processing may proceed; if a claim was written, its
        token is remembered so ``_release_url`` deletes only our own entry.
        """
        try:
            table = self._get_deduplication_table()

            # If table is None (e.g., in test environment), allow processing
            if table is None:
                logger.info(
                    f"DynamoDB deduplication unavailable, allowing processing: {url}"
                )
                return False

            # Conditional write keyed by canonical URL. DynamoDB TTL deletion is
            # lazy (can lag hours), so entries older than the processing window
            # (which matches the 5-minute Lambda timeout) are treated as stale
            # and may be taken over.
            cache_key = get_cache_key(url)
            now = int(time.time())
            token = uuid.uuid4().hex
            table.put_item(
                Item={
                    "url": cache_key,
                    "processing_started": now,
                    "lock_token": token,
                    "ttl": now + DEDUP_WINDOW_SECONDS,
                },
                ConditionExpression=(
                    "attribute_not_exists(#url) "
                    "OR processing_started < :stale_before"
                ),
                ExpressionAttributeNames={"#url": "url"},
                ExpressionAttributeValues={":stale_before": now - DEDUP_WINDOW_SECONDS},
            )
            self._dedup_tokens[cache_key] = token

            # If we get here, the URL was not being processed
            self.logger.info(f"Started processing URL: {url}")
            return False

        except ClientError as e:
            if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
                # URL is already being processed
                self.logger.info(f"URL already being processed: {url}")
                return True
            self.logger.error(f"Failed to check deduplication table: {str(e)}")
            # On error, allow processing to avoid blocking
            return False
        except BotoCoreError as e:
            self.logger.error(f"Failed to reach deduplication table: {str(e)}")
            return False

    def _release_url(self, url: str) -> None:
        """Delete our dedup claim for ``url`` so later shares are not skipped.

        Only deletes the entry if it still carries our token, so a claim taken
        over by another invocation (after ours went stale) is left intact.
        Never raises: a failed release just falls back to staleness expiry.
        """
        cache_key = get_cache_key(url)
        token = self._dedup_tokens.pop(cache_key, None)
        if token is None:
            return
        table = self._get_deduplication_table()
        if table is None:
            return
        try:
            table.delete_item(
                Key={"url": cache_key},
                ConditionExpression="lock_token = :token",
                ExpressionAttributeValues={":token": token},
            )
        except ClientError as e:
            if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
                self.logger.info(f"Dedup claim for {url} was taken over; kept")
            else:
                self.logger.warning(f"Failed to release dedup claim: {str(e)}")
        except BotoCoreError as e:
            self.logger.warning(f"Failed to release dedup claim: {str(e)}")

    async def process_event(
        self, event: Dict[str, Any], context: LambdaContext
    ) -> Dict[str, Any]:
        """
        Process incoming Lambda event with enhanced async processing.

        Args:
            event: Lambda event data
            context: Lambda context

        Returns:
            Response dictionary
        """
        start_time = time.time()

        try:
            # Parse SNS message or direct event
            if "Records" in event and event["Records"]:
                sns_message = json.loads(event["Records"][0]["Sns"]["Message"])
            else:
                sns_message = event

            # Validate event structure
            if not all(
                key in sns_message
                for key in ["channel", "message_ts", "unfurl_id", "links"]
            ):
                self.logger.error(
                    "Invalid event structure", extra={"event": sns_message}
                )
                return {
                    "statusCode": 400,
                    "body": json.dumps({"error": "Invalid event structure"}),
                }

            channel = sns_message["channel"]
            message_ts = sns_message["message_ts"]
            unfurl_id = sns_message["unfurl_id"]
            links = sns_message["links"]

            # Extract Instagram links, resolving share links to post URLs first
            resolved_share_urls = await self._resolve_share_links(links)
            instagram_links = self._extract_instagram_links(links, resolved_share_urls)

            if not instagram_links:
                self.logger.info("No Instagram links found in event")
                return {
                    "statusCode": 200,
                    "body": json.dumps({"message": "No Instagram links found"}),
                }

            self.logger.info(
                f"Processing {len(instagram_links)} Instagram links for "
                f"channel {channel}"
            )

            # Get Slack credentials
            slack_secrets = await self._get_secret(
                os.environ.get("SLACK_SECRET_NAME", "slack/unfurl-bot")
            )
            slack_token = slack_secrets["bot_token"]

            # Initialize async Slack client
            slack_client = AsyncWebClient(token=slack_token)

            # Process links concurrently for better performance.
            # Track which link each task belongs to: dedup skips can make the
            # task list shorter than instagram_links, so results must not be
            # matched back by index into instagram_links.
            pending_links: List[Dict[str, str]] = []
            try:
                tasks = []
                for link in instagram_links:
                    if self._is_url_being_processed(link["canonical_url"]):
                        self.logger.info(
                            f"Skipping URL {link['original_url']} "
                            "as it's being processed"
                        )
                        continue
                    pending_links.append(link)
                    tasks.append(self._process_single_link(link["canonical_url"]))

                # Execute all tasks concurrently
                unfurl_results = await asyncio.gather(*tasks, return_exceptions=True)
            finally:
                # Release dedup claims so the same link shared again later is
                # served (from cache) instead of being skipped until the claim
                # goes stale.
                for link in pending_links:
                    self._release_url(link["canonical_url"])

            # Collect successful unfurls
            unfurls = {}
            for link, result in zip(pending_links, unfurl_results):
                if isinstance(result, BaseException):
                    self.logger.error(
                        f"Error processing link {link['original_url']}: {str(result)}"
                    )
                    continue

                _, unfurl_data = result
                if unfurl_data:
                    unfurls[link["original_url"]] = unfurl_data

            # Send unfurls to Slack if any succeeded
            if unfurls:
                with logfire.span(
                    "slack.chat_unfurl", channel=channel, count=len(unfurls)
                ):
                    await self._send_unfurl_to_slack(
                        slack_client, channel, message_ts, unfurl_id, unfurls
                    )

                processing_time = time.time() - start_time

                m.total_processing_time_ms.record(int(processing_time * 1000))
                m.links_processed.add(len(instagram_links))
                m.unfurls_generated.add(len(unfurls))

                return {
                    "statusCode": 200,
                    "body": json.dumps(
                        {
                            "message": f"Processed {len(unfurls)} unfurls successfully",
                            "processing_time": processing_time,
                        }
                    ),
                }
            else:
                self.logger.warning("No unfurls generated from Instagram links")
                return {
                    "statusCode": 200,
                    "body": json.dumps({"message": "No unfurls generated"}),
                }

        except Exception as e:
            self.logger.error(
                f"Unexpected error in process_event: {str(e)}", exc_info=True
            )
            m.processing_errors.add(1)

            return {
                "statusCode": 500,
                "body": json.dumps({"error": "Internal server error"}),
            }

    async def _process_single_link(
        self, url: str
    ) -> tuple[str, Optional[Dict[str, Any]]]:
        """Process a single Instagram link with caching."""
        try:
            # Check cache first
            cached_data = await self._get_cached_unfurl(url)
            if cached_data:
                return url, cached_data

            # Fetch fresh data
            instagram_data = await self._fetch_instagram_data(url)

            if instagram_data:
                asset_manager = self._get_asset_manager()
                post_id = self._extract_instagram_id(url)
                target_url = instagram_data.get("image_url")

                if asset_manager is not None and target_url and post_id:
                    s3_url = await asset_manager.upload_image(target_url, post_id)
                    if s3_url:
                        instagram_data["image_url"] = s3_url
                        self.logger.info(f"Persisted asset for {post_id} to {s3_url}")

            # Format for Slack
            unfurl_data = self._format_unfurl_data(instagram_data)

            # Cache the result
            if unfurl_data:
                await self._cache_unfurl(url, unfurl_data)

            return url, unfurl_data

        except Exception as e:
            self.logger.error(f"Error processing link {url}: {str(e)}")
            return url, None

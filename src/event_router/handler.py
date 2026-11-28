"""Event router Lambda handler for Slack events.

Uses Logfire for unified observability - logs appear in both CloudWatch
(via console output) and Logfire platform (via OTLP).
"""

import hashlib
import hmac
import html
import json
import os
import time
from base64 import b64decode
from typing import Any, Dict, cast

import boto3
import logfire

# Type imports for boto3
from botocore.client import BaseClient
from opentelemetry.propagate import inject

from observability import metrics as m
from observability.logging import setup_logfire
from unfurl_processor.url_utils import is_supported_instagram_url

try:
    setup_logfire(enable_console_output=True)
except Exception as _setup_err:  # pragma: no cover - defensive
    print(f"setup_logfire failed; continuing without Logfire: {_setup_err}")

metrics = None  # consolidated metrics in Logfire

# Default AWS region to use when creating clients (helps unit tests)
DEFAULT_AWS_REGION = os.environ.get("AWS_DEFAULT_REGION", "us-east-2")
EXPECTED_SLACK_SIGNATURE_LENGTH = 67
MAX_LOGGED_UNSUPPORTED_URLS = 5


def get_sns_client() -> BaseClient:
    """Get SNS client."""
    return boto3.client("sns", region_name=DEFAULT_AWS_REGION)


def get_secrets_client() -> BaseClient:
    """Get Secrets Manager client."""
    return boto3.client("secretsmanager", region_name=DEFAULT_AWS_REGION)


def verify_slack_signature(
    body: str, timestamp: str, signature: str, signing_secret: str
) -> bool:
    """Verify the Slack request signature."""
    if not signature or not signing_secret:
        logfire.warning("Missing Slack signature or signing secret")
        return False

    if (
        not signature.startswith("v0=")
        or len(signature) != EXPECTED_SLACK_SIGNATURE_LENGTH
    ):
        logfire.warning("Malformed Slack signature")
        return False

    try:
        int(signature[3:], 16)
    except ValueError:
        logfire.warning("Malformed Slack signature")
        return False

    # Check timestamp to prevent replay attacks
    try:
        request_timestamp = float(timestamp)
    except (TypeError, ValueError):
        logfire.warning("Invalid Slack request timestamp", timestamp=timestamp)
        return False

    if abs(time.time() - request_timestamp) > 60 * 5:
        logfire.warning("Request timestamp is too old")
        return False

    # Create the signature base string
    sig_basestring = f"v0:{timestamp}:{body}"

    # Create a new HMAC object and compute the signature
    my_signature = (
        "v0="
        + hmac.new(
            signing_secret.encode(), sig_basestring.encode(), hashlib.sha256
        ).hexdigest()
    )

    # Compare signatures
    return hmac.compare_digest(my_signature, signature)


def get_slack_secret() -> Dict[str, str]:
    """Retrieve Slack secrets from AWS Secrets Manager."""
    secrets_client = get_secrets_client()

    try:
        response = secrets_client.get_secret_value(
            SecretId=os.environ.get("SLACK_SECRET_NAME", "unfurl-service/slack")
        )
        secret_string = json.loads(response["SecretString"])
        return cast(Dict[str, str], secret_string)
    except Exception:
        logfire.exception("Error retrieving Slack secret")
        raise


def _get_body_str(event: Dict[str, Any]) -> str:
    body = event.get("body") or ""
    if not isinstance(body, str):
        return ""

    if event.get("isBase64Encoded"):
        try:
            return b64decode(body).decode("utf-8")
        except Exception:
            logfire.exception("Failed to decode base64 request body")
            return ""

    return body


def _get_header(event: Dict[str, Any], name: str) -> str:
    header_name = name.lower()

    headers = event.get("headers") or {}
    if isinstance(headers, dict):
        for key, value in headers.items():
            if isinstance(key, str) and key.lower() == header_name and value:
                return str(value)

    multi_headers = event.get("multiValueHeaders") or {}
    if isinstance(multi_headers, dict):
        for key, values in multi_headers.items():
            if isinstance(key, str) and key.lower() == header_name and values:
                first = values[0] if isinstance(values, list) else values
                if first:
                    return str(first)

    return ""


def _parse_body_dict(body_str: str) -> Dict[str, Any]:
    if not body_str:
        return {}

    try:
        body = json.loads(body_str)
    except json.JSONDecodeError:
        return {}

    return body if isinstance(body, dict) else {}


def lambda_handler(event: Dict[str, Any], context: Any) -> Dict[str, Any]:
    """Lambda handler for Slack event routing."""
    body_str = _get_body_str(event)
    body = _parse_body_dict(body_str)
    event_data = body.get("event", {})
    event_type = event_data.get("type") if isinstance(event_data, dict) else None
    link_count = len(event_data.get("links", [])) if isinstance(event_data, dict) else 0

    logfire.info(
        "Received Slack request",
        request_id=getattr(context, "aws_request_id", None),
        body_type=body.get("type"),
        event_type=event_type,
        link_count=link_count,
        is_base64_encoded=bool(event.get("isBase64Encoded")),
    )

    try:
        # Get Slack signature headers
        slack_signature = _get_header(event, "X-Slack-Signature")
        slack_timestamp = _get_header(event, "X-Slack-Request-Timestamp")

        # Get signing secret
        secrets = get_slack_secret()
        signing_secret = secrets.get("signing_secret", "")

        if not verify_slack_signature(
            body_str, slack_timestamp, slack_signature, signing_secret
        ):
            logfire.warning("Invalid Slack signature")
            return {"statusCode": 401, "body": json.dumps({"error": "Unauthorized"})}

        # Ignore Slack retries — the original request is already processing
        retry_num = _get_header(event, "X-Slack-Retry-Num")
        if retry_num:
            logfire.info("Ignoring Slack retry", retry_num=retry_num)
            return {
                "statusCode": 200,
                "body": json.dumps({"ignored": "retry"}),
            }

        if body.get("type") == "url_verification":
            return {
                "statusCode": 200,
                "body": json.dumps({"challenge": body.get("challenge")}),
            }

        # Process the event
        event_data = body.get("event", {})
        event_type = event_data.get("type")

        if event_type == "link_shared":
            # Slack emits a preliminary link_shared event while the user is still
            # composing their message. These events have `channel="COMPOSER"` as a
            # placeholder and **must not** be unfurled — attempting to do so results
            # in Slack returning `cannot_unfurl_message` and prevents the real
            # unfurl for the actual channel.  We therefore short-circuit early and
            # mark the event as handled.

            channel_id = event_data.get("channel")

            if channel_id == "COMPOSER":
                logfire.info(
                    "Ignoring COMPOSER link_shared event",
                    link_count=len(event_data.get("links", [])),
                )

                # metrics consolidated in Logfire; no CloudWatch EMF emission

                return {
                    "statusCode": 200,
                    "body": json.dumps({"ignored": "COMPOSER channel"}),
                }

            # Process link_shared events
            links = event_data.get("links", [])
            instagram_links = []
            unsupported_urls = []
            for link in links:
                if not isinstance(link, dict):
                    continue

                # Decode HTML entities like &amp; -> &
                decoded_url = html.unescape(link.get("url", ""))
                if not decoded_url:
                    continue

                if is_supported_instagram_url(decoded_url):
                    instagram_links.append({**link, "url": decoded_url})
                else:
                    unsupported_urls.append(decoded_url)

            if unsupported_urls:
                # Without this, a URL shape we do not recognise is dropped
                # with no trace and the missing unfurl cannot be diagnosed.
                logfire.info(
                    "Ignoring unsupported links",
                    link_count=len(unsupported_urls),
                    urls=unsupported_urls[:MAX_LOGGED_UNSUPPORTED_URLS],
                )

            if instagram_links:
                # Publish to SNS for processing
                sns_client = get_sns_client()
                sns_topic_arn = os.environ.get("SNS_TOPIC_ARN")

                if not sns_topic_arn:
                    logfire.error("SNS_TOPIC_ARN not configured")
                    return {
                        "statusCode": 500,
                        "body": json.dumps({"error": "Internal server error"}),
                    }

                message = {
                    "channel": event_data.get("channel"),
                    "message_ts": event_data.get("message_ts"),
                    "unfurl_id": event_data.get("unfurl_id"),
                    "links": instagram_links,
                }

                # Inject W3C trace context into SNS attributes for cross-Lambda tracing
                carrier: dict[str, str] = {}
                inject(carrier)
                msg_attrs = {
                    k: {"DataType": "String", "StringValue": v}
                    for k, v in carrier.items()
                }
                msg_attrs["event_type"] = {
                    "DataType": "String",
                    "StringValue": event_type,
                }

                sns_client.publish(
                    TopicArn=sns_topic_arn,
                    Message=json.dumps(message),
                    MessageAttributes=msg_attrs,
                )

                logfire.info(
                    "Published Instagram links to SNS",
                    link_count=len(instagram_links),
                    channel=event_data.get("channel"),
                )

                # Example Logfire metric via centralized instruments
                m.links_processed.add(len(instagram_links))

        return {"statusCode": 200, "body": json.dumps({"status": "ok"})}

    except Exception:
        logfire.exception("Error processing event")
        return {
            "statusCode": 500,
            "body": json.dumps({"error": "Internal server error"}),
        }


try:
    logfire.instrument_aws_lambda(lambda_handler)
except Exception as _instr_err:  # pragma: no cover - defensive
    # Observability must fail open: a broken instrumentation dep must not
    # crash Lambda init and take the event router offline.
    print(
        "logfire.instrument_aws_lambda failed; continuing without it: " f"{_instr_err}"
    )

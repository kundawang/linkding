"""
Manual link health checks.

Checks whether bookmark URLs are still reachable. All requests go through the
SSRF-guarded :mod:`bookmarks.services.http_client`, so a URL (or a redirect
target) that resolves to a non-public address is refused and reported as
``blocked`` instead of being mistaken for a dead link.

Results are intentionally split into explainable categories instead of a
simple alive/dead flag:

- ``ok``: the server responded with a success status code
- ``error``: the server responded with an error status code such as 404. This
  is the only category that is treated as a permanently failed link.
- ``temporary``: the server responded with 429 or 503, which signals a
  temporary condition and must not mark a link as permanently dead
- ``unreachable``: no response could be obtained (timeouts, connection
  failures, DNS failures, TLS errors). This may be transient.
- ``blocked``: the request was refused by the SSRF policy

Each check makes exactly one HTTP request, follows redirects (every hop is
covered by the SSRF guard), uses a bounded timeout and does not download the
response body.
"""

import logging
import time
from dataclasses import dataclass
from datetime import UTC, datetime

import requests  # noqa: TID251 - exception types only
from django.conf import settings
from django.utils import timezone

from bookmarks.models import Bookmark, BookmarkHealthCheck
from bookmarks.services import http_client
from bookmarks.services.website_loader import fake_request_headers

logger = logging.getLogger(__name__)

# Status codes that signal a temporary condition rather than a dead link
TEMPORARY_STATUS_CODES = {429, 503}
MAX_DETAIL_LENGTH = 512


@dataclass
class HealthCheckOutcome:
    status: str
    detail: str
    http_status_code: int | None = None


def _truncate_detail(detail: str) -> str:
    if len(detail) > MAX_DETAIL_LENGTH:
        return detail[: MAX_DETAIL_LENGTH - 3] + "..."
    return detail


def check_url(url: str, timeout: float | None = None) -> HealthCheckOutcome:
    """
    Checks a single URL and returns an explainable outcome. Never raises for
    network or policy errors; only programming errors propagate.
    """
    if timeout is None:
        timeout = settings.LD_HEALTH_CHECK_TIMEOUT

    try:
        # Stream the response so that the body is not downloaded, then close
        # the connection immediately. Only the status line is needed.
        with http_client.get(
            url,
            timeout=timeout,
            headers=fake_request_headers(),
            stream=True,
            allow_redirects=True,
        ) as response:
            status_code = response.status_code
            redirect_count = len(response.history)
            final_url = response.url

        if status_code in TEMPORARY_STATUS_CODES:
            return HealthCheckOutcome(
                BookmarkHealthCheck.STATUS_TEMPORARY,
                f"HTTP {status_code}: service temporarily unavailable",
                status_code,
            )

        if 200 <= status_code < 400:
            detail = f"HTTP {status_code}"
            if redirect_count:
                detail += f" after {redirect_count} redirect(s) to {final_url}"
            return HealthCheckOutcome(
                BookmarkHealthCheck.STATUS_OK, detail, status_code
            )

        return HealthCheckOutcome(
            BookmarkHealthCheck.STATUS_ERROR,
            f"HTTP {status_code}: the server reported an error",
            status_code,
        )

    except http_client.BlockedAddressError as error:
        return HealthCheckOutcome(
            BookmarkHealthCheck.STATUS_BLOCKED,
            f"Blocked by security policy: refusing to connect to {error.host} "
            f"({error.address}), which is not a publicly routable address",
        )
    except requests.exceptions.ReadTimeout:
        return HealthCheckOutcome(
            BookmarkHealthCheck.STATUS_UNREACHABLE,
            f"Server did not respond within {timeout} seconds",
        )
    except requests.exceptions.ConnectTimeout:
        return HealthCheckOutcome(
            BookmarkHealthCheck.STATUS_UNREACHABLE,
            f"Connection timed out after {timeout} seconds",
        )
    except requests.exceptions.SSLError as error:
        return HealthCheckOutcome(
            BookmarkHealthCheck.STATUS_UNREACHABLE,
            f"TLS error: {_truncate_detail(str(error))}",
        )
    except requests.exceptions.ConnectionError as error:
        # Covers DNS resolution failures and refused/reset connections
        return HealthCheckOutcome(
            BookmarkHealthCheck.STATUS_UNREACHABLE,
            f"Connection error: {_truncate_detail(str(error))}",
        )
    except requests.exceptions.RequestException as error:
        return HealthCheckOutcome(
            BookmarkHealthCheck.STATUS_UNREACHABLE,
            f"Request failed: {_truncate_detail(str(error))}",
        )


def check_bookmark(bookmark: Bookmark) -> BookmarkHealthCheck:
    """
    Runs a health check for a bookmark and persists the result, replacing any
    previous result. The bookmark instance is not modified otherwise.
    """
    outcome = check_url(bookmark.url)
    health_check, _ = BookmarkHealthCheck.objects.update_or_create(
        bookmark=bookmark,
        defaults={
            "status": outcome.status,
            "detail": _truncate_detail(outcome.detail),
            "http_status_code": outcome.http_status_code,
            "checked_at": timezone.now(),
        },
    )
    return health_check


def get_batch_bookmarks(user, limit: int) -> list[Bookmark]:
    """
    Returns the bookmarks that the next bounded health check batch for a user
    should process. Bookmarks that were never checked or whose check is oldest
    come first, so repeatedly starting batches eventually covers a library
    that is larger than the batch limit.
    """
    from django.db.models.functions import Coalesce

    # All rows share the same explicit lower bound, so ordering by the
    # coalesced check time is deterministic across database backends
    never_checked = datetime.min.replace(tzinfo=UTC)
    return list(
        Bookmark.objects.filter(owner=user)
        .annotate(last_checked=Coalesce("health_check__checked_at", never_checked))
        .order_by("last_checked", "id")[:limit]
    )


def run_health_check_batch(user, bookmarks: list[Bookmark], delay: float) -> int:
    """
    Checks the given bookmarks sequentially with a small delay between
    requests to avoid hammering target sites. Returns the number of bookmarks
    that were checked.
    """
    checked = 0
    for index, bookmark in enumerate(bookmarks):
        if index > 0 and delay > 0:
            time.sleep(delay)
        try:
            check_bookmark(bookmark)
        except Exception as error:
            # A failure on one bookmark must not abort the whole batch
            logger.error(
                f"Health check failed for bookmark {bookmark.id}, url={bookmark.url}",
                exc_info=error,
            )
            continue
        checked += 1
    return checked

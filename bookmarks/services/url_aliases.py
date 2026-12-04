import logging
import time

from django.contrib.auth.models import User
from django.db import IntegrityError, OperationalError, transaction
from django.db.models import Q
from django.utils import timezone

from bookmarks.models import Bookmark, BookmarkUrlAlias
from bookmarks.utils import normalize_url
from bookmarks.validators import BookmarkURLValidator

logger = logging.getLogger(__name__)

# Number of retries when a transaction fails because the database could not
# acquire a lock. This mainly affects SQLite, which serializes all writers;
# row-level locking databases such as PostgreSQL block instead of failing.
_LOCK_RETRY_ATTEMPTS = 5
_LOCK_RETRY_DELAY = 0.05


class DuplicateUrlError(Exception):
    def __init__(self, url: str, bookmark: Bookmark = None):
        self.url = url
        self.bookmark = bookmark
        if bookmark:
            message = (
                f"URL '{url}' is already used by bookmark '{bookmark.resolved_title}'."
            )
        else:
            message = f"URL '{url}' already exists."
        super().__init__(message)


def _validate_url(url: str):
    # Reuse the same URL validation as the main bookmark URL, while still
    # allowing validation to be disabled via settings
    if url:
        BookmarkURLValidator()(url)


def _run_with_lock_retry(operation):
    """
    Runs an atomic operation, retrying on transient database lock errors.
    DuplicateUrlError and other application errors are propagated immediately.
    """
    last_error = None
    for attempt in range(_LOCK_RETRY_ATTEMPTS):
        try:
            return operation()
        except OperationalError as error:
            last_error = error
            logger.warning(
                "Database lock while modifying URL alias "
                f"(attempt {attempt + 1}/{_LOCK_RETRY_ATTEMPTS}): {error}"
            )
            time.sleep(_LOCK_RETRY_DELAY * (attempt + 1))
    raise last_error


def find_bookmark_for_url(user: User, url: str) -> Bookmark | None:
    """
    Returns the user's bookmark that uses the given URL as either its main URL
    or one of its aliases, or None if no match exists.
    """
    return Bookmark.query_existing(user, url).first()


def create_url_alias(bookmark: Bookmark, url: str, name: str = "") -> BookmarkUrlAlias:
    """
    Creates an additional URL for a bookmark.

    Raises DuplicateUrlError if the URL is already used by any of the owner's
    bookmarks, either as main URL or alias. The transaction with select_for_update
    and the final integrity check make this safe for concurrent additions.
    """
    url = (url or "").strip()
    name = (name or "").strip()
    _validate_url(url)

    def _create():
        with transaction.atomic():
            # Lock the owner's bookmark rows so that concurrent transactions cannot
            # both pass the duplicate check and insert the same URL
            list(
                Bookmark.objects.select_for_update().filter(owner=bookmark.owner_id)
            )

            existing = find_bookmark_for_url(bookmark.owner, url)
            if existing is not None:
                raise DuplicateUrlError(url, existing)

            now = timezone.now()
            new_alias = BookmarkUrlAlias(
                bookmark=bookmark,
                owner=bookmark.owner,
                url=url,
                name=name,
                date_added=now,
                date_modified=now,
            )
            try:
                new_alias.save()
            except IntegrityError as error:
                # Defense in depth for race conditions not covered by the row lock,
                # for example aliases inserted in another transaction
                raise DuplicateUrlError(url) from error
            return new_alias

    return _run_with_lock_retry(_create)


def update_url_alias(alias: BookmarkUrlAlias, **kwargs) -> BookmarkUrlAlias:
    """
    Renames an alias and/or changes its URL.

    Pass "url" and/or "name" as keyword arguments; omitted fields are left
    untouched. Raises DuplicateUrlError if the new URL collides with another
    bookmark or alias of the same owner. Only the alias is modified; the
    bookmark, its tags and other aliases remain untouched.
    """
    def _update():
        with transaction.atomic():
            list(
                Bookmark.objects.select_for_update().filter(
                    owner=alias.bookmark.owner_id
                )
            )

            if "url" in kwargs:
                url = kwargs["url"].strip()
                _validate_url(url)
                normalized_url = normalize_url(url)
                owner = alias.bookmark.owner
                # Collision with another alias of the same owner
                alias_collision = BookmarkUrlAlias.objects.filter(
                    bookmark__owner=owner
                ).exclude(pk=alias.pk).filter(
                    Q(url_normalized=normalized_url)
                    | Q(url_normalized="", url=url)
                ).exists()
                # Collision with another bookmark's main URL
                bookmark_collision = Bookmark.objects.filter(owner=owner).exclude(
                    pk=alias.bookmark_id
                ).filter(
                    Q(url_normalized=normalized_url)
                    | Q(url_normalized="", url=url)
                ).exists()
                if alias_collision or bookmark_collision:
                    raise DuplicateUrlError(url)
                alias.url = url

            if "name" in kwargs:
                alias.name = kwargs["name"].strip()

            alias.date_modified = timezone.now()
            try:
                alias.save()
            except IntegrityError as error:
                raise DuplicateUrlError(alias.url) from error

            return alias

    return _run_with_lock_retry(_update)


def delete_url_alias(alias: BookmarkUrlAlias):
    """
    Deletes a single alias without touching the bookmark, its tags or any
    other alias.
    """
    alias.delete()


def replace_bookmark_aliases(
    bookmark: Bookmark, aliases: list[dict]
) -> list[BookmarkUrlAlias]:
    """
    Replaces the full set of aliases for a bookmark with the given list,
    validating each URL for uniqueness within the owner's scope. Used by the
    API and forms which submit the complete alias list together with the
    bookmark.

    Each entry is a dict with optional "url" and "name" keys.
    """

    def _replace():
        with transaction.atomic():
            list(
                Bookmark.objects.select_for_update().filter(owner=bookmark.owner_id)
            )

            # De-duplicate the incoming URLs themselves and against the main URL
            bookmark_normalized = normalize_url(bookmark.url)
            seen_urls = {bookmark_normalized}
            sanitized = []
            for entry in aliases or []:
                url = (entry.get("url") or "").strip()
                if not url:
                    continue
                _validate_url(url)
                name = (entry.get("name") or "").strip()
                normalized_url = normalize_url(url)
                if normalized_url in seen_urls:
                    raise DuplicateUrlError(url)
                seen_urls.add(normalized_url)
                sanitized.append(
                    BookmarkUrlAlias(
                        bookmark=bookmark,
                        owner=bookmark.owner,
                        url=url,
                        name=name,
                    )
                )

            # Check against every other bookmark and alias of the same owner
            for new_alias in sanitized:
                existing = Bookmark.query_existing(
                    bookmark.owner, new_alias.url
                ).exclude(pk=bookmark.pk).first()
                if existing is not None:
                    raise DuplicateUrlError(new_alias.url, existing)

            bookmark.url_aliases.all().delete()
            now = timezone.now()
            for new_alias in sanitized:
                new_alias.date_added = now
                new_alias.date_modified = now
                new_alias.bookmark = bookmark
                new_alias.save()

            return list(bookmark.url_aliases.all())

    return _run_with_lock_retry(_replace)

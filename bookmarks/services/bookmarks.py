import logging

from django.db import transaction
from django.utils import timezone

from bookmarks.models import Bookmark, Tag, User, parse_tag_string
from bookmarks.services import auto_tagging, tasks, website_loader
from bookmarks.services.tags import get_or_create_tags

logger = logging.getLogger(__name__)


class TagReplaceError(Exception):
    """Raised when a tag replacement request cannot be applied as a whole."""


class TagNotFoundForReplacement(TagReplaceError):
    """Raised when the tag to replace does not belong to the current user."""


class BookmarksNotOwnedForReplacement(TagReplaceError):
    """Raised when a selected bookmark is not owned by the current user."""


def create_bookmark(
    bookmark: Bookmark,
    tag_string: str,
    current_user: User,
    disable_html_snapshot: bool = False,
):
    # If URL is already bookmarked, then update it
    existing_bookmark: Bookmark = Bookmark.query_existing(
        current_user, bookmark.url
    ).first()

    if existing_bookmark is not None:
        _merge_bookmark_data(bookmark, existing_bookmark)
        return update_bookmark(existing_bookmark, tag_string, current_user)

    # Set currently logged in user as owner
    bookmark.owner = current_user
    # Set dates only if not already provided
    # This allows to sync existing dates through the REST API for example
    if not bookmark.date_added:
        bookmark.date_added = timezone.now()
    if not bookmark.date_modified:
        bookmark.date_modified = timezone.now()
    bookmark.save()
    # Update tag list
    _update_bookmark_tags(bookmark, tag_string, current_user)
    bookmark.save()
    # Create snapshot on web archive
    tasks.create_web_archive_snapshot(current_user, bookmark, False)
    # Load favicon
    tasks.load_favicon(current_user, bookmark)
    # Load preview image
    tasks.load_preview_image(current_user, bookmark)
    # Create HTML snapshot
    if (
        current_user.profile.enable_automatic_html_snapshots
        and not disable_html_snapshot
    ):
        tasks.create_html_snapshot(bookmark)

    return bookmark


def update_bookmark(bookmark: Bookmark, tag_string, current_user: User):
    # Detect URL change
    original_bookmark = Bookmark.objects.get(id=bookmark.id)
    has_url_changed = original_bookmark.url != bookmark.url
    # Update tag list
    _update_bookmark_tags(bookmark, tag_string, current_user)
    # Update dates
    bookmark.date_modified = timezone.now()
    bookmark.save()
    # Update favicon
    tasks.load_favicon(current_user, bookmark)
    # Update preview image
    tasks.load_preview_image(current_user, bookmark)

    if has_url_changed:
        # Update web archive snapshot, if URL changed
        tasks.create_web_archive_snapshot(current_user, bookmark, True)

    return bookmark


def enhance_with_website_metadata(bookmark: Bookmark):
    metadata = website_loader.load_website_metadata(bookmark.url)
    if not bookmark.title:
        bookmark.title = metadata.title or ""

    if not bookmark.description:
        bookmark.description = metadata.description or ""

    bookmark.save()


def archive_bookmark(bookmark: Bookmark):
    bookmark.is_archived = True
    bookmark.date_modified = timezone.now()
    bookmark.save()
    return bookmark


def archive_bookmarks(bookmark_ids: [int | str], current_user: User):
    sanitized_bookmark_ids = _sanitize_id_list(bookmark_ids)

    Bookmark.objects.filter(owner=current_user, id__in=sanitized_bookmark_ids).update(
        is_archived=True, date_modified=timezone.now()
    )


def unarchive_bookmark(bookmark: Bookmark):
    bookmark.is_archived = False
    bookmark.date_modified = timezone.now()
    bookmark.save()
    return bookmark


def unarchive_bookmarks(bookmark_ids: [int | str], current_user: User):
    sanitized_bookmark_ids = _sanitize_id_list(bookmark_ids)

    Bookmark.objects.filter(owner=current_user, id__in=sanitized_bookmark_ids).update(
        is_archived=False, date_modified=timezone.now()
    )


def delete_bookmarks(bookmark_ids: [int | str], current_user: User):
    sanitized_bookmark_ids = _sanitize_id_list(bookmark_ids)

    Bookmark.objects.filter(owner=current_user, id__in=sanitized_bookmark_ids).delete()


def tag_bookmarks(bookmark_ids: [int | str], tag_string: str, current_user: User):
    sanitized_bookmark_ids = _sanitize_id_list(bookmark_ids)
    owned_bookmark_ids = Bookmark.objects.filter(
        owner=current_user, id__in=sanitized_bookmark_ids
    ).values_list("id", flat=True)
    tag_names = parse_tag_string(tag_string)
    tags = get_or_create_tags(tag_names, current_user)

    BookmarkToTagRelationShip = Bookmark.tags.through
    relationships = []
    for tag in tags:
        for bookmark_id in owned_bookmark_ids:
            relationships.append(
                BookmarkToTagRelationShip(bookmark_id=bookmark_id, tag=tag)
            )

    # Insert all bookmark -> tag associations at once, should ignore errors if association already exists
    BookmarkToTagRelationShip.objects.bulk_create(relationships, ignore_conflicts=True)
    Bookmark.objects.filter(id__in=owned_bookmark_ids).update(
        date_modified=timezone.now()
    )


def untag_bookmarks(bookmark_ids: [int | str], tag_string: str, current_user: User):
    sanitized_bookmark_ids = _sanitize_id_list(bookmark_ids)
    owned_bookmark_ids = Bookmark.objects.filter(
        owner=current_user, id__in=sanitized_bookmark_ids
    ).values_list("id", flat=True)
    tag_names = parse_tag_string(tag_string)
    tags = get_or_create_tags(tag_names, current_user)

    BookmarkToTagRelationShip = Bookmark.tags.through
    for tag in tags:
        # Remove all bookmark -> tag associations for the owned bookmarks and the current tag
        BookmarkToTagRelationShip.objects.filter(
            bookmark_id__in=owned_bookmark_ids, tag=tag
        ).delete()

    Bookmark.objects.filter(id__in=owned_bookmark_ids).update(
        date_modified=timezone.now()
    )


def replace_tag_bookmarks(
    bookmark_ids: [int | str],
    old_tag_string: str,
    new_tag_string: str,
    current_user: User,
):
    """Atomically replace a tag on the given bookmarks.

    Only the selected bookmarks that currently have the old tag are modified: the
    old tag association is removed and an association with the new tag is added.
    All other tags, as well as bookmarks that are not selected, are left untouched.
    The new tag may be an existing tag or a new one.

    The operation is all-or-nothing: if the old tag does not belong to the current
    user, if any selected bookmark is not owned by the current user, or if any write
    fails, the batch is rolled back and the original tag associations are preserved.
    """
    BookmarkToTagRelationShip = Bookmark.tags.through

    with transaction.atomic():
        old_tag_names = parse_tag_string(old_tag_string)
        new_tag_names = parse_tag_string(new_tag_string)
        if len(old_tag_names) != 1:
            raise TagReplaceError("Please specify exactly one tag to replace.")
        if len(new_tag_names) != 1:
            raise TagReplaceError("Please specify exactly one replacement tag.")
        old_tag_name = old_tag_names[0]
        new_tag_name = new_tag_names[0]

        sanitized_bookmark_ids = _sanitize_id_list(bookmark_ids)
        # Collapse duplicates, but keep the original order for deterministic updates
        selected_bookmark_ids = list(dict.fromkeys(sanitized_bookmark_ids))
        if not selected_bookmark_ids:
            return

        owned_bookmark_ids = list(
            Bookmark.objects.filter(
                owner=current_user, id__in=selected_bookmark_ids
            ).values_list("id", flat=True)
        )
        if len(owned_bookmark_ids) != len(selected_bookmark_ids):
            raise BookmarksNotOwnedForReplacement(
                "Cannot replace tags on bookmarks owned by another user."
            )

        old_tag = Tag.objects.filter(
            name__iexact=old_tag_name, owner=current_user
        ).first()
        if old_tag is None:
            raise TagNotFoundForReplacement(f'Tag "{old_tag_name}" does not exist.')

        # Replacing a tag with itself (ignoring case) is a no-op and must not
        # create duplicate associations when the request is repeated.
        if old_tag.name.lower() == new_tag_name.lower():
            return

        # Only bookmarks that actually have the old tag are affected. Bookmarks
        # that were selected but do not have the old tag keep their tags as-is.
        affected_bookmark_ids = list(
            Bookmark.objects.filter(
                id__in=owned_bookmark_ids, tags=old_tag
            ).values_list("id", flat=True)
        )
        if not affected_bookmark_ids:
            return

        new_tag = get_or_create_tags([new_tag_name], current_user)[0]

        # Remove the old association for the affected bookmarks only
        BookmarkToTagRelationShip.objects.filter(
            bookmark_id__in=affected_bookmark_ids, tag=old_tag
        ).delete()

        # Add the new association, ignoring conflicts so that bookmarks which
        # already have the new tag do not get duplicate associations
        relationships = [
            BookmarkToTagRelationShip(bookmark_id=bookmark_id, tag=new_tag)
            for bookmark_id in affected_bookmark_ids
        ]
        BookmarkToTagRelationShip.objects.bulk_create(
            relationships, ignore_conflicts=True
        )

        Bookmark.objects.filter(id__in=affected_bookmark_ids).update(
            date_modified=timezone.now()
        )


def mark_bookmarks_as_read(bookmark_ids: [int | str], current_user: User):
    sanitized_bookmark_ids = _sanitize_id_list(bookmark_ids)

    Bookmark.objects.filter(owner=current_user, id__in=sanitized_bookmark_ids).update(
        unread=False, date_modified=timezone.now()
    )


def mark_bookmarks_as_unread(bookmark_ids: [int | str], current_user: User):
    sanitized_bookmark_ids = _sanitize_id_list(bookmark_ids)

    Bookmark.objects.filter(owner=current_user, id__in=sanitized_bookmark_ids).update(
        unread=True, date_modified=timezone.now()
    )


def share_bookmarks(bookmark_ids: [int | str], current_user: User):
    sanitized_bookmark_ids = _sanitize_id_list(bookmark_ids)

    Bookmark.objects.filter(owner=current_user, id__in=sanitized_bookmark_ids).update(
        shared=True, date_modified=timezone.now()
    )


def unshare_bookmarks(bookmark_ids: [int | str], current_user: User):
    sanitized_bookmark_ids = _sanitize_id_list(bookmark_ids)

    Bookmark.objects.filter(owner=current_user, id__in=sanitized_bookmark_ids).update(
        shared=False, date_modified=timezone.now()
    )


def refresh_bookmarks_metadata(bookmark_ids: [int | str], current_user: User):
    sanitized_bookmark_ids = _sanitize_id_list(bookmark_ids)
    owned_bookmarks = Bookmark.objects.filter(
        owner=current_user, id__in=sanitized_bookmark_ids
    )

    for bookmark in owned_bookmarks:
        tasks.refresh_metadata(bookmark)
        tasks.load_preview_image(current_user, bookmark)


def create_html_snapshots(bookmark_ids: list[int | str], current_user: User):
    sanitized_bookmark_ids = _sanitize_id_list(bookmark_ids)
    owned_bookmarks = Bookmark.objects.filter(
        owner=current_user, id__in=sanitized_bookmark_ids
    )

    tasks.create_html_snapshots(owned_bookmarks)


def _merge_bookmark_data(from_bookmark: Bookmark, to_bookmark: Bookmark):
    to_bookmark.title = from_bookmark.title
    to_bookmark.description = from_bookmark.description
    to_bookmark.notes = from_bookmark.notes
    to_bookmark.unread = from_bookmark.unread
    to_bookmark.shared = from_bookmark.shared


def _update_bookmark_tags(bookmark: Bookmark, tag_string: str, user: User):
    tag_names = parse_tag_string(tag_string)

    if user.profile.auto_tagging_rules:
        try:
            auto_tag_names = auto_tagging.get_tags(
                user.profile.auto_tagging_rules, bookmark.url
            )
            for auto_tag_name in auto_tag_names:
                if auto_tag_name not in tag_names:
                    tag_names.append(auto_tag_name)
        except Exception as e:
            logger.error(
                f"Failed to auto-tag bookmark. url={bookmark.url}",
                exc_info=e,
            )

    tags = get_or_create_tags(tag_names, user)
    bookmark.tags.set(tags)


def _sanitize_id_list(bookmark_ids: [int | str]) -> [int]:
    # Convert string ids to int if necessary
    return [int(bm_id) if isinstance(bm_id, str) else bm_id for bm_id in bookmark_ids]

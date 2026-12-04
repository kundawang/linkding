import logging

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import HttpResponseRedirect
from django.shortcuts import render
from django.urls import reverse

from bookmarks.models import Bookmark
from bookmarks.services import ai_tag_suggestions
from bookmarks.type_defs import HttpRequest
from bookmarks.utils import get_safe_return_url

logger = logging.getLogger(__name__)

ERROR_MESSAGES = {
    ai_tag_suggestions.AITagSuggestionError.CODE_RATE_LIMITED: (
        "AI tag suggestions were skipped because the model quota was reached. "
        "Existing tags were left unchanged."
    ),
    ai_tag_suggestions.AITagSuggestionError.CODE_INVALID_RESPONSE: (
        "AI tag suggestions were skipped because the model returned an unexpected "
        "response. Existing tags were left unchanged."
    ),
    ai_tag_suggestions.AITagSuggestionError.CODE_UNAVAILABLE: (
        "AI tag suggestions are currently unavailable. Existing tags were left "
        "unchanged."
    ),
}

FEATURE_DISABLED_MESSAGE = "AI tag suggestions are not enabled for your profile."
SELECTION_SESSION_KEY = ai_tag_suggestions.SELECTION_SESSION_KEY


def error_message(error: ai_tag_suggestions.AITagSuggestionError) -> str:
    unavailable = ai_tag_suggestions.AITagSuggestionError.CODE_UNAVAILABLE
    return ERROR_MESSAGES.get(error.code, ERROR_MESSAGES[unavailable])


def default_return_url() -> str:
    return reverse("linkding:bookmarks.index")


def get_return_url(request: HttpRequest) -> str:
    return get_safe_return_url(
        request.POST.get("return_url") or request.GET.get("return_url"),
        default_return_url(),
    )


def get_owned_bookmarks(bookmark_ids, user) -> list[Bookmark]:
    if hasattr(bookmark_ids, "values_list"):
        bookmark_ids = bookmark_ids.values_list("id", flat=True)
    sanitized_ids = []
    for bookmark_id in bookmark_ids:
        try:
            sanitized_ids.append(int(bookmark_id))
        except (TypeError, ValueError):
            continue
    return list(
        Bookmark.objects.filter(owner=user, id__in=sanitized_ids)
        .prefetch_related("tags")
        .order_by("id")
    )


def render_preview(request: HttpRequest, bookmarks: list[Bookmark], requested: int = 0):
    """
    Build a preview of AI tag suggestions for the given bookmarks.

    This is read-only: no bookmark or tag is modified here. Bookmarks that do
    not belong to the user must already have been filtered out by the caller.
    """
    return_url = get_return_url(request)

    if not ai_tag_suggestions.is_enabled(request.user_profile):
        messages.error(request, FEATURE_DISABLED_MESSAGE)
        return HttpResponseRedirect(return_url)

    if not bookmarks:
        messages.error(request, "No bookmarks were selected.")
        return HttpResponseRedirect(return_url)

    try:
        result = ai_tag_suggestions.suggest_tags(bookmarks, request.user)
    except ai_tag_suggestions.AITagSuggestionError as error:
        # Failure must not change anything: existing tags, including tags
        # produced by the URL based auto tagging rules, stay as they are.
        logger.warning("AI tag suggestion request failed: %s", error)
        messages.error(request, error_message(error))
        return HttpResponseRedirect(return_url)

    if requested and requested > len(bookmarks):
        result.total_requested = requested
        result.truncated = True

    return render(
        request,
        "bookmarks/ai_tag_suggestions/preview.html",
        {
            "result": result,
            "return_url": return_url,
            "apply_url": reverse("linkding:bookmarks.ai_tags.apply"),
        },
    )


@login_required
def preview(request: HttpRequest):
    """
    Standalone preview endpoint.

    Accepts a selection from the session (set by the bulk action) or explicit
    bookmark ids from the query string. Either way, only bookmarks owned by the
    current user are loaded, so suggestions are isolated between users.
    """
    selection = request.session.pop(SELECTION_SESSION_KEY, None)
    raw_ids = request.GET.get("bookmark_ids", "")
    requested = _parse_requested(request.GET.get("requested"))

    if not raw_ids and selection:
        bookmark_ids = selection.get("bookmark_ids", [])
        requested = selection.get("requested", requested)
    else:
        bookmark_ids = [value for value in raw_ids.split(",") if value]

    if not bookmark_ids:
        messages.error(request, "No bookmarks were selected.")
        return HttpResponseRedirect(get_return_url(request))

    bookmarks = get_owned_bookmarks(bookmark_ids, request.user)
    return render_preview(request, bookmarks, requested=requested)


def _parse_requested(value) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


@login_required
def apply(request: HttpRequest):
    """
    Apply the tag candidates the user confirmed in the preview.

    Selections are sent as ``tags_<bookmark id>`` form fields. Every tag name
    is validated again against the user's existing tags, so the client can not
    smuggle in invented tags. Bookmarks that were deleted after the preview was
    shown are skipped instead of being written to.
    """
    return_url = get_return_url(request)

    if not ai_tag_suggestions.is_enabled(request.user_profile):
        messages.error(request, FEATURE_DISABLED_MESSAGE)
        return HttpResponseRedirect(return_url)

    selections = {}
    for key in request.POST:
        if not key.startswith("tags_"):
            continue
        try:
            bookmark_id = int(key[len("tags_") :])
        except ValueError:
            continue
        tag_names = [name for name in request.POST.getlist(key) if name]
        if tag_names:
            selections[bookmark_id] = tag_names

    if not selections:
        messages.info(request, "No tags were selected.")
        return HttpResponseRedirect(return_url)

    result = ai_tag_suggestions.apply_suggestions(selections, request.user)

    if result.applied_tags:
        message = (
            f"Added {result.applied_tags} tag(s) to "
            f"{result.applied_bookmarks} bookmark(s)."
        )
    else:
        message = "No tags were added."
    if result.ignored_tags:
        message += f" Ignored {result.ignored_tags} invalid or duplicate tag(s)."
    if result.skipped_bookmarks:
        message += (
            f" Skipped {result.skipped_bookmarks} bookmark(s) that no longer exist."
        )
    messages.success(request, message)

    return HttpResponseRedirect(return_url)

"""
AI-powered tag suggestions.

The service sends a strict allow-list of bookmark text fields to the
configured Anthropic model, and only returns *candidates*. Nothing is written
to the database until the user explicitly confirms the suggestions. Candidate
tags are restricted to tag names that already exist for the user, so tags
invented by the model are never applied.

This module never reads the bookmark URL, ids or owner information into the
prompt; only ``ALLOWED_TEXT_FIELDS`` are sent, and each bookmark is referred to
by an opaque reference that is local to a single request.
"""

import json
import logging
from dataclasses import dataclass, field

import anthropic
from django.conf import settings
from django.utils import timezone

from bookmarks.models import Bookmark, Tag, User, sanitize_tag_name

logger = logging.getLogger(__name__)

TAG_NAME_MAX_LENGTH = Tag._meta.get_field("name").max_length
MAX_TAGS_PER_BOOKMARK = 5
MAX_REASON_LENGTH = 200
MAX_TAGS_IN_PROMPT = 200

# The only bookmark fields that may be sent to the model.
ALLOWED_TEXT_FIELDS = ("title", "description", "notes")

SYSTEM_PROMPT = """\
You suggest existing tags for bookmarks in a bookmark manager.

You are given a list of existing tag names and a list of bookmarks with the
text the user allowed to share (title, description and notes).

Rules:
- Only suggest tags from the provided list of existing tag names.
- Match tag names case-insensitively and copy them exactly as they appear in the list.
- Never invent new tag names. If nothing in the list fits a bookmark, return an
  empty tag list for it.
- Suggest at most 5 tags per bookmark, and only tags that are clearly supported
  by the bookmark text.
- Give a short reason (at most 200 characters) for each suggested tag.
- If a bookmark has no usable text, return an empty tag list for it.
"""

RESPONSE_SCHEMA = {
    "type": "object",
    "properties": {
        "suggestions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "ref": {"type": "string"},
                    "tags": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "name": {"type": "string"},
                                "reason": {"type": "string"},
                            },
                            "required": ["name", "reason"],
                            "additionalProperties": False,
                        },
                    },
                },
                "required": ["ref", "tags"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["suggestions"],
    "additionalProperties": False,
}


# Session key used to hand a bulk selection over to the preview page.
SELECTION_SESSION_KEY = "ai_tag_suggestion_selection"


class AITagSuggestionError(Exception):
    """Raised when tag suggestions could not be generated."""

    CODE_RATE_LIMITED = "rate_limited"
    CODE_UNAVAILABLE = "unavailable"
    CODE_INVALID_RESPONSE = "invalid_response"

    def __init__(self, message: str, code: str = CODE_UNAVAILABLE):
        super().__init__(message)
        self.code = code


@dataclass
class TagCandidate:
    name: str
    reason: str


@dataclass
class SkippedTag:
    name: str
    reason: str


@dataclass
class BookmarkSuggestion:
    bookmark: Bookmark
    candidates: list[TagCandidate] = field(default_factory=list)
    skipped: list[SkippedTag] = field(default_factory=list)


@dataclass
class SuggestionResult:
    suggestions: list[BookmarkSuggestion] = field(default_factory=list)
    total_requested: int = 0
    truncated: bool = False


@dataclass
class ApplyResult:
    applied_tags: int = 0
    applied_bookmarks: int = 0
    skipped_bookmarks: int = 0
    ignored_tags: int = 0


def is_available() -> bool:
    """Whether the server has an AI provider configured at all."""
    return bool(settings.LD_AI_TAG_SUGGESTIONS_API_KEY)


def is_enabled(profile) -> bool:
    """Whether AI tag suggestions are available and enabled for the profile."""
    return is_available() and bool(profile and profile.enable_ai_tag_suggestions)


def build_allowed_text(bookmark: Bookmark) -> dict[str, str]:
    """Return the only bookmark text that is allowed to be sent to the model."""
    max_chars = settings.LD_AI_TAG_SUGGESTIONS_MAX_TEXT_CHARS
    result = {}
    for field_name in ALLOWED_TEXT_FIELDS:
        value = (getattr(bookmark, field_name) or "").strip()
        if not value:
            continue
        if len(value) > max_chars:
            value = value[:max_chars].rstrip()
        result[field_name] = value
    return result


def suggest_tags(
    bookmarks: list[Bookmark], user: User, client=None
) -> SuggestionResult:
    """
    Generate tag candidates for the given bookmarks owned by ``user``.

    Raises ``AITagSuggestionError`` if the provider fails. Callers must treat
    that as a no-op: no bookmark or tag is modified by this function.
    """
    if not is_available():
        raise AITagSuggestionError(
            "AI tag suggestions are not configured.",
            AITagSuggestionError.CODE_UNAVAILABLE,
        )

    max_bookmarks = settings.LD_AI_TAG_SUGGESTIONS_MAX_BOOKMARKS
    result = SuggestionResult(total_requested=len(bookmarks))
    if len(bookmarks) > max_bookmarks:
        bookmarks = bookmarks[:max_bookmarks]
        result.truncated = True

    existing_tags = sorted(
        Tag.objects.filter(owner=user).values_list("name", flat=True), key=str.lower
    )
    # Validate model output against every existing tag, not only against the
    # subset that fits into the prompt.
    existing_by_lower = {name.lower(): name for name in existing_tags}

    # Bookmarks without any allowed text cannot produce suggestions
    texts = []
    for bookmark in bookmarks:
        text = build_allowed_text(bookmark)
        if text:
            texts.append((bookmark, text))
    if not texts:
        return result

    client = client or _create_client()
    batch_size = max(1, settings.LD_AI_TAG_SUGGESTIONS_BATCH_SIZE)
    raw_by_bookmark = {}

    for offset in range(0, len(texts), batch_size):
        batch = texts[offset : offset + batch_size]
        raw_by_bookmark.update(
            _request_batch(client, batch, existing_tags[:MAX_TAGS_IN_PROMPT])
        )

    current_tags_by_bookmark = {
        bookmark.id: {name.lower() for name in bookmark.tag_names}
        for bookmark, _ in texts
    }

    suggestions_by_id = {}
    for bookmark, _ in texts:
        candidates = []
        skipped = []
        seen = set()
        for raw in raw_by_bookmark.get(bookmark.id, []):
            name = sanitize_tag_name(str(raw.get("name", "")))
            reason = str(raw.get("reason", "")).strip()[:MAX_REASON_LENGTH]
            lower = name.lower()
            if not name or len(name) > TAG_NAME_MAX_LENGTH:
                skipped.append(SkippedTag(name or "(empty)", "invalid tag name"))
                continue
            if lower in seen:
                skipped.append(SkippedTag(name, "duplicate suggestion"))
                continue
            seen.add(lower)
            if lower in current_tags_by_bookmark[bookmark.id]:
                skipped.append(SkippedTag(name, "already tagged"))
                continue
            if lower not in existing_by_lower:
                # Model invented a tag that does not exist for the user
                skipped.append(SkippedTag(name, "unknown tag"))
                continue
            if len(candidates) >= MAX_TAGS_PER_BOOKMARK:
                skipped.append(SkippedTag(name, "too many suggestions"))
                continue
            candidates.append(
                TagCandidate(name=existing_by_lower[lower], reason=reason)
            )

        suggestions_by_id[bookmark.id] = BookmarkSuggestion(
            bookmark=bookmark, candidates=candidates, skipped=skipped
        )

    # Keep input order and include bookmarks without candidates so the preview
    # can show them.
    result.suggestions = [suggestions_by_id[bookmark.id] for bookmark, _ in texts]

    return result


def _create_client():
    return anthropic.Anthropic(
        api_key=settings.LD_AI_TAG_SUGGESTIONS_API_KEY,
        timeout=settings.LD_AI_TAG_SUGGESTIONS_TIMEOUT_SEC,
    )


def _request_batch(client, batch, existing_tags: list[str]) -> dict[int, list[dict]]:
    payload = {
        "existing_tags": existing_tags,
        "bookmarks": [
            {"ref": f"b{index + 1}", **text} for index, (_, text) in enumerate(batch)
        ],
    }
    try:
        response = client.messages.create(
            model=settings.LD_AI_TAG_SUGGESTIONS_MODEL,
            max_tokens=8192,
            system=SYSTEM_PROMPT,
            messages=[
                {
                    "role": "user",
                    "content": json.dumps(payload, ensure_ascii=False),
                }
            ],
            output_config={
                "effort": "low",
                "format": {
                    "type": "json_schema",
                    "schema": RESPONSE_SCHEMA,
                },
            },
        )
        if getattr(response, "stop_reason", None) == "refusal":
            raise AITagSuggestionError(
                "The AI provider declined to generate tag suggestions.",
                AITagSuggestionError.CODE_INVALID_RESPONSE,
            )
        text = next(
            block.text
            for block in response.content
            if getattr(block, "type", "") == "text"
        )
        data = json.loads(text)
    except AITagSuggestionError:
        raise
    except anthropic.RateLimitError as error:
        raise AITagSuggestionError(
            "The AI provider rate limit was reached.",
            AITagSuggestionError.CODE_RATE_LIMITED,
        ) from error
    except Exception as error:
        logger.error("Failed to generate AI tag suggestions", exc_info=error)
        raise AITagSuggestionError(
            "AI tag suggestions are currently unavailable.",
            AITagSuggestionError.CODE_UNAVAILABLE,
        ) from error

    if not isinstance(data, dict) or not isinstance(data.get("suggestions"), list):
        raise AITagSuggestionError(
            "The AI provider returned an unexpected response.",
            AITagSuggestionError.CODE_INVALID_RESPONSE,
        )

    raw_by_bookmark = {}
    for entry in data["suggestions"]:
        if not isinstance(entry, dict):
            continue
        ref = entry.get("ref")
        tags = entry.get("tags")
        if not isinstance(ref, str) or not isinstance(tags, list):
            continue
        try:
            index = int(ref.removeprefix("b"))
        except ValueError:
            continue
        if index < 1 or index > len(batch):
            continue
        bookmark = batch[index - 1][0]
        raw_by_bookmark[bookmark.id] = [tag for tag in tags if isinstance(tag, dict)]
        # A malformed entry means we have no trustworthy tags for that bookmark
        if not all(
            isinstance(tag.get("name"), str) and isinstance(tag.get("reason"), str)
            for tag in raw_by_bookmark[bookmark.id]
        ):
            raw_by_bookmark[bookmark.id] = []

    return raw_by_bookmark


def apply_suggestions(selections: dict[int, list[str]], user: User) -> ApplyResult:
    """
    Apply confirmed tag suggestions.

    ``selections`` maps bookmark ids to the tag names the user confirmed.
    Bookmarks that no longer exist (or are not owned by the user) and tag
    names that do not exist for the user are skipped. Existing tags, including
    those added by auto tagging rules, are never removed.
    """
    result = ApplyResult()
    if not selections:
        return result

    requested_ids = set()
    for bookmark_id in selections:
        try:
            requested_ids.add(int(bookmark_id))
        except (TypeError, ValueError):
            continue
    bookmarks = list(Bookmark.objects.filter(owner=user, id__in=list(requested_ids)))
    result.skipped_bookmarks = len(requested_ids) - len(bookmarks)

    tag_by_lower = {tag.name.lower(): tag for tag in Tag.objects.filter(owner=user)}

    through_model = Bookmark.tags.through
    seen_pairs = set()
    for bookmark in bookmarks:
        raw_names = selections.get(bookmark.id, [])
        if not isinstance(raw_names, (list, tuple)):
            continue
        for raw_name in raw_names:
            name = sanitize_tag_name(str(raw_name))
            tag = tag_by_lower.get(name.lower())
            if not name or tag is None or len(name) > TAG_NAME_MAX_LENGTH:
                # Never write tags invented by the model or by the client
                result.ignored_tags += 1
                continue
            pair = (bookmark.id, tag.id)
            if pair in seen_pairs:
                result.ignored_tags += 1
                continue
            seen_pairs.add(pair)

    existing_pairs = (
        set(
            through_model.objects.filter(
                bookmark_id__in=[pair[0] for pair in seen_pairs],
                tag_id__in=[pair[1] for pair in seen_pairs],
            ).values_list("bookmark_id", "tag_id")
        )
        & seen_pairs
    )
    new_pairs = seen_pairs - existing_pairs
    if new_pairs:
        through_model.objects.bulk_create(
            [
                through_model(bookmark_id=bookmark_id, tag_id=tag_id)
                for bookmark_id, tag_id in new_pairs
            ],
            ignore_conflicts=True,
        )
        Bookmark.objects.filter(
            id__in={bookmark_id for bookmark_id, _ in new_pairs}
        ).update(date_modified=timezone.now())

    result.applied_tags = len(new_pairs)
    result.applied_bookmarks = len({bookmark_id for bookmark_id, _ in new_pairs})
    result.ignored_tags += len(seen_pairs & existing_pairs)
    return result

import json
import os
from unittest.mock import Mock, patch

import anthropic
from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse

from bookmarks.models import Bookmark, Tag
from bookmarks.services import ai_tag_suggestions
from bookmarks.tests.helpers import BookmarkFactoryMixin, HtmlTestMixin

RESPONSES_FILE = os.path.join(
    os.path.dirname(__file__), "resources", "ai_tag_suggestions_responses.json"
)


def load_responses():
    with open(RESPONSES_FILE, encoding="utf-8") as f:
        return json.load(f)["scenarios"]


def build_model_response(payload: dict):
    """Build a fake Anthropic response whose text block contains the JSON payload."""
    text_block = Mock()
    text_block.type = "text"
    text_block.text = json.dumps(payload)
    response = Mock()
    response.content = [text_block]
    return response


class AITagSuggestionsTestCaseMixin:
    def enable_ai(self, profile=None):
        profile = profile or self.get_or_create_test_user().profile
        profile.enable_ai_tag_suggestions = True
        profile.save()
        return profile

    def setup_user_with_vocabulary(self, username, bookmarks, tag_names):
        user = User.objects.create_user(username, f"{username}@example.com", "pw")
        for tag_name in tag_names:
            Tag.objects.create(name=tag_name, owner=user, date_added=timezone_now())
        saved = []
        for data in bookmarks:
            # The ref is only used to build the recorded response, never stored
            saved.append(
                self.setup_bookmark(
                    user=user,
                    url=f"https://example.com/{username}/{data['ref']}",
                    title=data["title"],
                    description=data["description"],
                    notes=data.get("notes", ""),
                )
            )
        return user, saved


def timezone_now():
    from django.utils import timezone

    return timezone.now()


class SuggestTagsServiceTestCase(
    TestCase, BookmarkFactoryMixin, AITagSuggestionsTestCaseMixin
):
    def setUp(self):
        self.responses = load_responses()
        self.alice_scenario = self.responses["two_users"]["alice"]
        self.bob_scenario = self.responses["two_users"]["bob"]

    def test_build_allowed_text_only_includes_allowed_fields(self):
        bookmark = self.setup_bookmark(
            url="https://secret.example.com/path?token=abc",
            title="Title",
            description="Description",
            notes="Notes",
        )

        text = ai_tag_suggestions.build_allowed_text(bookmark)

        self.assertEqual(
            text, {"title": "Title", "description": "Description", "notes": "Notes"}
        )
        serialized = json.dumps(text)
        self.assertNotIn("secret.example.com", serialized)
        self.assertNotIn("token=abc", serialized)

    @override_settings(LD_AI_TAG_SUGGESTIONS_MAX_TEXT_CHARS=10)
    def test_build_allowed_text_truncates_long_fields(self):
        bookmark = self.setup_bookmark(title="a" * 50, description="", notes="")

        text = ai_tag_suggestions.build_allowed_text(bookmark)

        self.assertEqual(len(text["title"]), 10)

    @override_settings(LD_AI_TAG_SUGGESTIONS_API_KEY="")
    def test_suggest_tags_fails_when_not_configured(self):
        bookmark = self.setup_bookmark()

        with self.assertRaises(ai_tag_suggestions.AITagSuggestionError):
            ai_tag_suggestions.suggest_tags([bookmark], self.get_or_create_test_user())

    @override_settings(LD_AI_TAG_SUGGESTIONS_API_KEY="test-key")
    def test_suggest_tags_returns_candidates_for_existing_tags(self):
        scenario = self.alice_scenario
        user, bookmarks = self.setup_user_with_vocabulary(
            "alice", scenario["bookmarks"], scenario["existing_tags"]
        )
        client = Mock()
        client.messages.create.return_value = build_model_response(scenario["response"])

        result = ai_tag_suggestions.suggest_tags(bookmarks, user, client=client)

        self.assertEqual(len(result.suggestions), 2)
        first, second = result.suggestions
        self.assertEqual([c.name for c in first.candidates], ["python"])
        self.assertEqual([c.name for c in second.candidates], ["django", "performance"])
        self.assertTrue(all(c.reason for c in second.candidates))

        # No tag was written as a side effect
        self.assertEqual(set(bookmarks[0].tags.values_list("name", flat=True)), set())
        self.assertEqual(set(bookmarks[1].tags.values_list("name", flat=True)), set())

    @override_settings(LD_AI_TAG_SUGGESTIONS_API_KEY="test-key")
    def test_suggest_tags_sends_only_allowed_text_and_existing_tags(self):
        user = self.get_or_create_test_user()
        Tag.objects.create(name="python", owner=user, date_added=timezone_now())
        bookmark = self.setup_bookmark(
            user=user,
            url="https://internal.example.com/secret",
            title="Python",
            description="A description",
            notes="Some notes",
        )
        client = Mock()
        client.messages.create.return_value = build_model_response(
            {"suggestions": [{"ref": "b1", "tags": []}]}
        )

        ai_tag_suggestions.suggest_tags([bookmark], user, client=client)

        call = client.messages.create.call_args
        payload = json.loads(call.kwargs["messages"][0]["content"])
        self.assertEqual(payload["existing_tags"], ["python"])
        self.assertEqual(len(payload["bookmarks"]), 1)
        sent = payload["bookmarks"][0]
        self.assertEqual(set(sent.keys()), {"ref", "title", "description", "notes"})
        self.assertNotIn("internal.example.com", json.dumps(payload))
        self.assertNotIn("secret", json.dumps(payload))
        self.assertEqual(
            set(sent.keys()) - {"ref", "title", "description", "notes"}, set()
        )
        self.assertEqual(call.kwargs["output_config"]["format"]["type"], "json_schema")

    @override_settings(LD_AI_TAG_SUGGESTIONS_API_KEY="test-key")
    def test_suggest_tags_never_returns_invented_or_duplicate_tags(self):
        scenario = self.responses["untrusted_tags"]
        user, bookmarks = self.setup_user_with_vocabulary(
            "untrusted", scenario["bookmarks"], scenario["existing_tags"]
        )
        # Already applied tag must not be suggested again
        bookmarks[0].tags.add(Tag.objects.get(owner=user, name="rust"))
        client = Mock()
        client.messages.create.return_value = build_model_response(scenario["response"])

        result = ai_tag_suggestions.suggest_tags(bookmarks, user, client=client)

        suggestion = result.suggestions[0]
        self.assertEqual([c.name for c in suggestion.candidates], ["memory-safety"])
        reasons = {skipped.reason for skipped in suggestion.skipped}
        for expected in scenario["expected_skipped_reasons"]:
            self.assertIn(expected, reasons)

    @override_settings(LD_AI_TAG_SUGGESTIONS_API_KEY="test-key")
    def test_suggest_tags_does_not_send_bookmarks_without_allowed_text(self):
        user = self.get_or_create_test_user()
        empty = self.setup_bookmark(user=user, title="", description="", notes="")
        client = Mock()
        client.messages.create.return_value = build_model_response({"suggestions": []})

        result = ai_tag_suggestions.suggest_tags([empty], user, client=client)

        self.assertEqual(result.suggestions, [])
        client.messages.create.assert_not_called()

    @override_settings(LD_AI_TAG_SUGGESTIONS_API_KEY="test-key")
    def test_suggest_tags_raises_rate_limited_error(self):
        user = self.get_or_create_test_user()
        bookmark = self.setup_bookmark(user=user, title="Title")
        client = Mock()
        client.messages.create.side_effect = anthropic.RateLimitError(
            message="rate limited", response=Mock(), body=None
        )

        with self.assertRaises(ai_tag_suggestions.AITagSuggestionError) as ctx:
            ai_tag_suggestions.suggest_tags([bookmark], user, client=client)

        self.assertEqual(
            ctx.exception.code,
            ai_tag_suggestions.AITagSuggestionError.CODE_RATE_LIMITED,
        )

    @override_settings(LD_AI_TAG_SUGGESTIONS_API_KEY="test-key")
    def test_suggest_tags_raises_unavailable_error_on_provider_failure(self):
        user = self.get_or_create_test_user()
        bookmark = self.setup_bookmark(user=user, title="Title")
        client = Mock()
        client.messages.create.side_effect = anthropic.APIConnectionError(
            request=Mock()
        )

        with self.assertRaises(ai_tag_suggestions.AITagSuggestionError) as ctx:
            ai_tag_suggestions.suggest_tags([bookmark], user, client=client)

        self.assertEqual(
            ctx.exception.code,
            ai_tag_suggestions.AITagSuggestionError.CODE_UNAVAILABLE,
        )

    @override_settings(LD_AI_TAG_SUGGESTIONS_API_KEY="test-key")
    def test_apply_suggestions_adds_confirmed_tags_only(self):
        user = self.get_or_create_test_user()
        python = Tag.objects.create(
            name="python", owner=user, date_added=timezone_now()
        )
        Tag.objects.create(name="django", owner=user, date_added=timezone_now())
        bookmark = self.setup_bookmark(user=user, url="https://example.com/a")

        result = ai_tag_suggestions.apply_suggestions({bookmark.id: ["python"]}, user)

        self.assertEqual(result.applied_tags, 1)
        self.assertEqual(result.applied_bookmarks, 1)
        self.assertEqual(set(bookmark.tags.values_list("name", flat=True)), {"python"})
        self.assertEqual(python.name, "python")

    @override_settings(LD_AI_TAG_SUGGESTIONS_API_KEY="test-key")
    def test_apply_suggestions_ignores_malformed_bookmark_ids(self):
        user = self.get_or_create_test_user()
        Tag.objects.create(name="python", owner=user, date_added=timezone_now())

        result = ai_tag_suggestions.apply_suggestions(
            {"not-a-number": ["python"], "": ["python"]}, user
        )

        self.assertEqual(result.applied_tags, 0)

    @override_settings(LD_AI_TAG_SUGGESTIONS_API_KEY="test-key")
    def test_suggest_tags_drops_entries_with_malformed_tags(self):
        user = self.get_or_create_test_user()
        Tag.objects.create(name="python", owner=user, date_added=timezone_now())
        bookmark = self.setup_bookmark(user=user, title="Python")
        client = Mock()
        client.messages.create.return_value = build_model_response(
            {
                "suggestions": [
                    {"ref": "b1", "tags": [{"name": "python"}, {"reason": "x"}]},
                    {"ref": "b99", "tags": [{"name": "python", "reason": "x"}]},
                    {"ref": "invalid", "tags": []},
                ]
            }
        )

        result = ai_tag_suggestions.suggest_tags([bookmark], user, client=client)

        # The b1 entry is malformed, so none of its tags are trusted
        self.assertEqual(len(result.suggestions), 1)
        self.assertEqual(result.suggestions[0].candidates, [])

    @override_settings(LD_AI_TAG_SUGGESTIONS_API_KEY="test-key")
    def test_suggest_tags_raises_invalid_response_error(self):
        user = self.get_or_create_test_user()
        bookmark = self.setup_bookmark(user=user, title="Python")
        client = Mock()
        response = Mock()
        text_block = Mock()
        text_block.type = "text"
        text_block.text = "not json"
        response.content = [text_block]
        client.messages.create.return_value = response

        with self.assertRaises(ai_tag_suggestions.AITagSuggestionError) as ctx:
            ai_tag_suggestions.suggest_tags([bookmark], user, client=client)

        self.assertEqual(
            ctx.exception.code,
            ai_tag_suggestions.AITagSuggestionError.CODE_UNAVAILABLE,
        )
        self.assertEqual(bookmark.tags.count(), 0)

    @override_settings(LD_AI_TAG_SUGGESTIONS_API_KEY="test-key")
    def test_suggest_tags_marks_result_truncated(self):
        user = self.get_or_create_test_user()
        Tag.objects.create(name="python", owner=user, date_added=timezone_now())
        bookmarks = [
            self.setup_bookmark(user=user, title="Python", url=f"https://x.com/{i}")
            for i in range(3)
        ]
        client = Mock()
        client.messages.create.return_value = build_model_response({"suggestions": []})

        with override_settings(LD_AI_TAG_SUGGESTIONS_MAX_BOOKMARKS=2):
            result = ai_tag_suggestions.suggest_tags(bookmarks, user, client=client)

        self.assertTrue(result.truncated)
        self.assertEqual(result.total_requested, 3)
        self.assertEqual(len(result.suggestions), 2)

    @override_settings(LD_AI_TAG_SUGGESTIONS_API_KEY="test-key")
    def test_apply_suggestions_ignores_invented_tags(self):
        user = self.get_or_create_test_user()
        Tag.objects.create(name="python", owner=user, date_added=timezone_now())
        bookmark = self.setup_bookmark(user=user, url="https://example.com/a")

        result = ai_tag_suggestions.apply_suggestions(
            {bookmark.id: ["python", "invented-tag"]}, user
        )

        self.assertEqual(result.applied_tags, 1)
        self.assertEqual(result.ignored_tags, 1)
        self.assertEqual(set(bookmark.tags.values_list("name", flat=True)), {"python"})
        self.assertFalse(Tag.objects.filter(name="invented-tag").exists())

    @override_settings(LD_AI_TAG_SUGGESTIONS_API_KEY="test-key")
    def test_apply_suggestions_skips_deleted_bookmarks(self):
        user = self.get_or_create_test_user()
        Tag.objects.create(name="python", owner=user, date_added=timezone_now())
        deleted = self.setup_bookmark(user=user, url="https://example.com/deleted")
        surviving = self.setup_bookmark(user=user, url="https://example.com/kept")
        deleted_id = deleted.id
        deleted.delete()

        result = ai_tag_suggestions.apply_suggestions(
            {deleted_id: ["python"], surviving.id: ["python"]}, user
        )

        self.assertEqual(result.skipped_bookmarks, 1)
        self.assertEqual(result.applied_bookmarks, 1)
        self.assertEqual(set(surviving.tags.values_list("name", flat=True)), {"python"})
        self.assertFalse(Bookmark.objects.filter(id=deleted_id).exists())

    @override_settings(LD_AI_TAG_SUGGESTIONS_API_KEY="test-key")
    def test_apply_suggestions_does_not_create_duplicate_relations(self):
        user = self.get_or_create_test_user()
        python = Tag.objects.create(
            name="python", owner=user, date_added=timezone_now()
        )
        bookmark = self.setup_bookmark(user=user, url="https://example.com/a")
        bookmark.tags.add(python)

        result = ai_tag_suggestions.apply_suggestions(
            {bookmark.id: ["python", "Python"]}, user
        )

        self.assertEqual(result.applied_tags, 0)
        self.assertEqual(bookmark.tags.count(), 1)

    @override_settings(LD_AI_TAG_SUGGESTIONS_API_KEY="test-key")
    def test_apply_suggestions_preserves_existing_auto_tags(self):
        user = self.get_or_create_test_user()
        auto = Tag.objects.create(name="auto", owner=user, date_added=timezone_now())
        Tag.objects.create(name="python", owner=user, date_added=timezone_now())
        bookmark = self.setup_bookmark(user=user, url="https://example.com/a")
        bookmark.tags.add(auto)

        ai_tag_suggestions.apply_suggestions({bookmark.id: ["python"]}, user)

        self.assertEqual(
            set(bookmark.tags.values_list("name", flat=True)), {"auto", "python"}
        )

    @override_settings(LD_AI_TAG_SUGGESTIONS_API_KEY="test-key")
    def test_apply_suggestions_skips_other_users_bookmarks(self):
        alice = self.setup_user(name="alice")
        bob = self.setup_user(name="bob")
        Tag.objects.create(name="python", owner=alice, date_added=timezone_now())
        Tag.objects.create(name="python", owner=bob, date_added=timezone_now())
        alice_bookmark = self.setup_bookmark(user=alice, url="https://example.com/a")

        result = ai_tag_suggestions.apply_suggestions(
            {alice_bookmark.id: ["python"]}, bob
        )

        self.assertEqual(result.applied_tags, 0)
        self.assertEqual(result.skipped_bookmarks, 1)
        self.assertEqual(alice_bookmark.tags.count(), 0)


class AITagSuggestionsViewTestCase(
    TestCase, BookmarkFactoryMixin, HtmlTestMixin, AITagSuggestionsTestCaseMixin
):
    def setUp(self):
        self.responses = load_responses()
        self.user = self.get_or_create_test_user()
        self.enable_ai(self.user.profile)
        self.client.force_login(self.user)

    def test_bulk_action_is_hidden_when_feature_is_not_configured(self):
        response = self.client.get(reverse("linkding:bookmarks.index"))

        self.assertNotContains(response, "Suggest tags with AI")

    @override_settings(LD_AI_TAG_SUGGESTIONS_API_KEY="test-key")
    def test_bulk_action_is_hidden_when_profile_flag_is_off(self):
        profile = self.user.profile
        profile.enable_ai_tag_suggestions = False
        profile.save()

        response = self.client.get(reverse("linkding:bookmarks.index"))

        self.assertNotContains(response, "Suggest tags with AI")

    @override_settings(LD_AI_TAG_SUGGESTIONS_API_KEY="test-key")
    def test_bulk_action_is_shown_when_enabled(self):
        response = self.client.get(reverse("linkding:bookmarks.index"))

        self.assertContains(response, "Suggest tags with AI")

    @override_settings(LD_AI_TAG_SUGGESTIONS_API_KEY="test-key")
    def test_preview_endpoint_returns_candidates_without_writing(self):
        scenario = self.responses["two_users"]["alice"]
        user, bookmarks = self.setup_user_with_vocabulary(
            "alice", scenario["bookmarks"], scenario["existing_tags"]
        )
        self.client.force_login(user)
        self.enable_ai(user.profile)
        ids = ",".join(str(bookmark.id) for bookmark in bookmarks)
        client = Mock()
        client.messages.create.return_value = build_model_response(scenario["response"])

        with patch(
            "bookmarks.services.ai_tag_suggestions._create_client",
            return_value=client,
        ):
            response = self.client.get(
                reverse("linkding:bookmarks.ai_tags.preview") + f"?bookmark_ids={ids}"
            )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "AI tag suggestions")
        self.assertContains(response, 'value="python"')
        self.assertContains(response, 'value="django"')
        # Nothing written yet
        for bookmark in bookmarks:
            self.assertEqual(bookmark.tags.count(), 0)

    @override_settings(LD_AI_TAG_SUGGESTIONS_API_KEY="test-key")
    def test_preview_endpoint_ignores_other_users_bookmarks(self):
        alice = self.setup_user(name="alice")
        alice_bookmark = self.setup_bookmark(
            user=alice, url="https://example.com/alice", title="Alice bookmark"
        )
        self.client.force_login(self.user)
        self.enable_ai(self.user.profile)
        client = Mock()
        client.messages.create.return_value = build_model_response(
            {"suggestions": [{"ref": "b1", "tags": []}]}
        )

        with patch(
            "bookmarks.services.ai_tag_suggestions._create_client",
            return_value=client,
        ):
            response = self.client.get(
                reverse("linkding:bookmarks.ai_tags.preview")
                + f"?bookmark_ids={alice_bookmark.id}"
            )

        self.assertEqual(response.status_code, 302)
        client.messages.create.assert_not_called()

    @override_settings(LD_AI_TAG_SUGGESTIONS_API_KEY="test-key")
    def test_bulk_action_redirects_to_preview(self):
        user = self.user
        Tag.objects.create(name="python", owner=user, date_added=timezone_now())
        bookmarks = self.setup_numbered_bookmarks(3, with_tags=False)
        client = Mock()
        client.messages.create.return_value = build_model_response(
            {"suggestions": [{"ref": "b1", "tags": []}]}
        )

        with patch(
            "bookmarks.services.ai_tag_suggestions._create_client",
            return_value=client,
        ):
            response = self.client.post(
                reverse("linkding:bookmarks.index.action"),
                {
                    "bulk_execute": "",
                    "bulk_action": "bulk_suggest_tags",
                    "bookmark_id": [str(bookmark.id) for bookmark in bookmarks],
                },
                follow=True,
            )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "AI tag suggestions")
        for bookmark in bookmarks:
            self.assertEqual(bookmark.tags.count(), 0)

    @override_settings(LD_AI_TAG_SUGGESTIONS_API_KEY="test-key")
    def test_preview_then_confirm_end_to_end(self):
        scenario = self.responses["two_users"]["alice"]
        user, bookmarks = self.setup_user_with_vocabulary(
            "alice", scenario["bookmarks"], scenario["existing_tags"]
        )
        self.client.force_login(user)
        self.enable_ai(user.profile)
        ids = ",".join(str(bookmark.id) for bookmark in bookmarks)
        client = Mock()
        client.messages.create.return_value = build_model_response(scenario["response"])

        with patch(
            "bookmarks.services.ai_tag_suggestions._create_client",
            return_value=client,
        ):
            preview = self.client.get(
                reverse("linkding:bookmarks.ai_tags.preview") + f"?bookmark_ids={ids}"
            )

        # Preview lists candidates but writes nothing
        self.assertContains(preview, 'value="python"')
        for bookmark in bookmarks:
            self.assertEqual(bookmark.tags.count(), 0)

        # User confirms everything from the preview
        response = self.client.post(
            reverse("linkding:bookmarks.ai_tags.apply"),
            {
                f"tags_{bookmarks[0].id}": ["python"],
                f"tags_{bookmarks[1].id}": ["django", "performance"],
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            set(bookmarks[0].tags.values_list("name", flat=True)), {"python"}
        )
        self.assertEqual(
            set(bookmarks[1].tags.values_list("name", flat=True)),
            {"django", "performance"},
        )

    @override_settings(LD_AI_TAG_SUGGESTIONS_API_KEY="test-key")
    def test_apply_endpoint_writes_confirmed_tags(self):
        user = self.user
        Tag.objects.create(name="python", owner=user, date_added=timezone_now())
        bookmark = self.setup_bookmark(
            user=user, url="https://example.com/a", title="Python"
        )

        response = self.client.post(
            reverse("linkding:bookmarks.ai_tags.apply"),
            {f"tags_{bookmark.id}": ["python"]},
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(set(bookmark.tags.values_list("name", flat=True)), {"python"})

    @override_settings(LD_AI_TAG_SUGGESTIONS_API_KEY="test-key")
    def test_apply_endpoint_rejects_invented_tags(self):
        user = self.user
        Tag.objects.create(name="python", owner=user, date_added=timezone_now())
        bookmark = self.setup_bookmark(user=user, url="https://example.com/a")

        self.client.post(
            reverse("linkding:bookmarks.ai_tags.apply"),
            {f"tags_{bookmark.id}": ["python", "invented-tag"]},
        )

        self.assertEqual(set(bookmark.tags.values_list("name", flat=True)), {"python"})
        self.assertFalse(Tag.objects.filter(name="invented-tag").exists())

    @override_settings(LD_AI_TAG_SUGGESTIONS_API_KEY="test-key")
    def test_apply_endpoint_skips_already_deleted_bookmark(self):
        user = self.user
        Tag.objects.create(name="python", owner=user, date_added=timezone_now())
        bookmark = self.setup_bookmark(user=user, url="https://example.com/a")
        bookmark_id = bookmark.id
        bookmark.delete()

        self.client.post(
            reverse("linkding:bookmarks.ai_tags.apply"),
            {f"tags_{bookmark.id}": ["python"]},
        )

        self.assertFalse(Bookmark.objects.filter(id=bookmark_id).exists())

    @override_settings(LD_AI_TAG_SUGGESTIONS_API_KEY="test-key")
    def test_apply_endpoint_keeps_existing_tags_on_failure(self):
        user = self.user
        auto = Tag.objects.create(name="auto", owner=user, date_added=timezone_now())
        Tag.objects.create(name="python", owner=user, date_added=timezone_now())
        bookmark = self.setup_bookmark(user=user, url="https://example.com/a")
        bookmark.tags.add(auto)
        client = Mock()
        client.messages.create.side_effect = anthropic.APIConnectionError(
            request=Mock()
        )

        with patch(
            "bookmarks.services.ai_tag_suggestions._create_client",
            return_value=client,
        ):
            response = self.client.get(
                reverse("linkding:bookmarks.ai_tags.preview")
                + f"?bookmark_ids={bookmark.id}"
            )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(set(bookmark.tags.values_list("name", flat=True)), {"auto"})

    @override_settings(LD_AI_TAG_SUGGESTIONS_API_KEY="test-key")
    def test_preview_endpoint_covers_both_users_in_isolation(self):
        alice_scenario = self.responses["two_users"]["alice"]
        bob_scenario = self.responses["two_users"]["bob"]
        alice, alice_bookmarks = self.setup_user_with_vocabulary(
            "alice", alice_scenario["bookmarks"], alice_scenario["existing_tags"]
        )
        bob, bob_bookmarks = self.setup_user_with_vocabulary(
            "bob", bob_scenario["bookmarks"], bob_scenario["existing_tags"]
        )

        def fake_client_for(user, payload):
            client = Mock()
            client.messages.create.return_value = build_model_response(payload)
            return client

        # Alice sees only her own tag vocabulary
        self.client.force_login(alice)
        self.enable_ai(alice.profile)
        with patch(
            "bookmarks.services.ai_tag_suggestions._create_client",
            return_value=fake_client_for(alice, alice_scenario["response"]),
        ):
            alice_response = self.client.get(
                reverse("linkding:bookmarks.ai_tags.preview")
                + "?bookmark_ids="
                + ",".join(str(bookmark.id) for bookmark in alice_bookmarks)
                + f"&bob={bob_bookmarks[0].id}"
            )
        alice_html = alice_response.content.decode()
        self.assertNotIn("sourdough", alice_html.lower())
        self.assertNotIn("baking", alice_html)

        # Bob sees only his own tag vocabulary
        self.client.force_login(bob)
        self.enable_ai(bob.profile)
        with patch(
            "bookmarks.services.ai_tag_suggestions._create_client",
            return_value=fake_client_for(bob, bob_scenario["response"]),
        ):
            bob_response = self.client.get(
                reverse("linkding:bookmarks.ai_tags.preview")
                + "?bookmark_ids="
                + ",".join(str(bookmark.id) for bookmark in bob_bookmarks)
                + f"&alice={alice_bookmarks[0].id}"
            )
        bob_html = bob_response.content.decode()
        self.assertNotIn("asyncio", bob_html.lower())
        self.assertNotIn("django", bob_html)
        self.assertContains(bob_response, "baking")

        self.assertEqual(alice_bookmarks[0].tags.count(), 0)
        self.assertEqual(bob_bookmarks[0].tags.count(), 0)


class AITagSuggestionsSettingsTestCase(TestCase, BookmarkFactoryMixin, HtmlTestMixin):
    def setUp(self):
        self.user = self.get_or_create_test_user()
        self.client.force_login(self.user)

    def create_profile_form_data(self, overrides=None):
        form_data = {
            "update_profile": "",
            "theme": "auto",
            "bookmark_date_display": "relative",
            "bookmark_description_display": "inline",
            "bookmark_description_max_lines": 1,
            "bookmark_link_target": "_blank",
            "web_archive_integration": "disabled",
            "enable_sharing": False,
            "enable_public_sharing": False,
            "enable_favicons": False,
            "enable_preview_images": False,
            "enable_automatic_html_snapshots": True,
            "tag_search": "strict",
            "tag_grouping": "alphabetical",
            "display_url": False,
            "display_view_bookmark_action": True,
            "display_edit_bookmark_action": True,
            "display_archive_bookmark_action": True,
            "display_remove_bookmark_action": True,
            "permanent_notes": False,
            "custom_css": "",
            "auto_tagging_rules": "",
            "enable_ai_tag_suggestions": False,
            "items_per_page": "30",
            "sticky_pagination": False,
            "collapse_side_panel": False,
            "hide_bundles": False,
            "legacy_search": False,
        }
        return {**form_data, **(overrides or {})}

    def test_setting_is_hidden_when_not_configured(self):
        response = self.client.get(reverse("linkding:settings.general"))

        self.assertNotContains(response, "Enable AI tag suggestions")

    @override_settings(LD_AI_TAG_SUGGESTIONS_API_KEY="test-key")
    def test_setting_is_shown_when_configured(self):
        response = self.client.get(reverse("linkding:settings.general"))

        self.assertContains(response, "Enable AI tag suggestions")

    @override_settings(LD_AI_TAG_SUGGESTIONS_API_KEY="test-key")
    def test_enabling_setting_persists(self):
        form_data = self.create_profile_form_data({"enable_ai_tag_suggestions": True})

        self.client.post(reverse("linkding:settings.update"), form_data)

        self.user.profile.refresh_from_db()
        self.assertTrue(self.user.profile.enable_ai_tag_suggestions)

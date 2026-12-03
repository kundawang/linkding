from datetime import timedelta

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from bookmarks import queries
from bookmarks.models import ApiToken, BookmarkSearch
from bookmarks.tests.helpers import BookmarkFactoryMixin, HtmlTestMixin


class BundleSearchQueryTestCase(TestCase, BookmarkFactoryMixin, HtmlTestMixin):
    """
    Verifies that bundle searches use the same query syntax and semantics as
    the regular bookmark search, and that all entry points (count, preview,
    list, API) share the same filter semantics.

    Uses six fixed bookmarks with hand-computed expected result sets:

    - b1: "Python tutorial"                        (no tags)
    - b2: "Go patterns"                            (no tags)
    - b3: "Python and Go compared"                 (tags: dev)
    - b4: "Python developer wanted"                (tags: recruiting)
    - b5: "Rust handbook"                          (tags: dev)
    - b6: "Go engineer needed"                     (tags: recruiting, dev)
    """

    def setUp(self) -> None:
        self.user = self.get_or_create_test_user()
        self.client.force_login(user=self.user)
        self.profile = self.user.profile

        now = timezone.now()
        tag_dev = self.setup_tag(name="dev")
        tag_recruiting = self.setup_tag(name="recruiting")

        # date_added increases from b1 (oldest) to b6 (newest) so that the
        # default sort order (-date_added) is deterministic
        self.b1 = self.setup_bookmark(
            title="Python tutorial", added=now - timedelta(days=6)
        )
        self.b2 = self.setup_bookmark(
            title="Go patterns", added=now - timedelta(days=5)
        )
        self.b3 = self.setup_bookmark(
            title="Python and Go compared",
            tags=[tag_dev],
            added=now - timedelta(days=4),
        )
        self.b4 = self.setup_bookmark(
            title="Python developer wanted",
            tags=[tag_recruiting],
            added=now - timedelta(days=3),
        )
        self.b5 = self.setup_bookmark(
            title="Rust handbook", tags=[tag_dev], added=now - timedelta(days=2)
        )
        self.b6 = self.setup_bookmark(
            title="Go engineer needed",
            tags=[tag_recruiting, tag_dev],
            added=now - timedelta(days=1),
        )

    def query_count(self, bundle):
        search = BookmarkSearch(q="", bundle=bundle)
        return queries.query_bookmarks(self.user, self.profile, search).count()

    def query_list(self, bundle):
        search = BookmarkSearch(q="", bundle=bundle)
        return list(queries.query_bookmarks(self.user, self.profile, search))

    def assert_list_view(self, bundle, expected):
        response = self.client.get(
            reverse("linkding:bookmarks.index"), {"bundle": bundle.id}
        )
        self.assertEqual(response.status_code, 200)
        for bookmark in [self.b1, self.b2, self.b3, self.b4, self.b5, self.b6]:
            if bookmark in expected:
                self.assertContains(response, bookmark.title)
            else:
                self.assertNotContains(response, bookmark.title)

    def assert_preview_view(self, search_query, expected):
        response = self.client.get(
            reverse("linkding:bundles.preview"), {"search": search_query}
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response, f"Found {len(expected)} bookmarks matching this bundle"
        )
        for bookmark in [self.b1, self.b2, self.b3, self.b4, self.b5, self.b6]:
            if bookmark in expected:
                self.assertContains(response, bookmark.title)
            else:
                self.assertNotContains(response, bookmark.title)

    def assert_api_list(self, bundle, expected):
        response = self.client.get(
            reverse("linkding:bookmark-list"), {"bundle": bundle.id}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["count"], len(expected))
        result_ids = [result["id"] for result in response.data["results"]]
        self.assertEqual(result_ids, [bookmark.id for bookmark in expected])

    def assert_all_entry_points(self, search_query, expected):
        """Check count, preview, list and API against the expected set."""
        bundle = self.setup_bundle(search=search_query)

        # Count (query layer, also used for pagination counts)
        self.assertEqual(self.query_count(bundle), len(expected))
        # List order: default sort is -date_added
        self.assertEqual(self.query_list(bundle), expected)
        # Preview
        self.assert_preview_view(search_query, expected)
        # Bookmark list view
        self.assert_list_view(bundle, expected)
        # API
        self.assert_api_list(bundle, expected)

    def test_boolean_query_with_parentheses_or_and_not_tag(self):
        # (python or go) and not #recruiting
        # b1: python, no recruiting -> match
        # b2: go, no recruiting -> match
        # b3: python/go, tagged dev -> match
        # b4: python, but tagged recruiting -> excluded
        # b5: no python/go -> excluded
        # b6: go, but tagged recruiting -> excluded
        # Default sort (-date_added): b3, b2, b1
        self.assert_all_entry_points(
            "(python or go) and not #recruiting", [self.b3, self.b2, self.b1]
        )

    def test_tag_condition(self):
        # #dev -> b3, b5, b6 (newest first)
        self.assert_all_entry_points("#dev", [self.b6, self.b5, self.b3])

    def test_not_tag_condition(self):
        # not #recruiting -> b1, b2, b3, b5 (newest first)
        self.assert_all_entry_points(
            "not #recruiting", [self.b5, self.b3, self.b2, self.b1]
        )

    def test_or_without_parentheses_respects_precedence(self):
        # python or go and #dev == python or (go and #dev)
        # python -> b1, b3, b4; go and #dev -> b6
        # -> b1, b3, b4, b6 (newest first)
        self.assert_all_entry_points(
            "python or go and #dev", [self.b6, self.b4, self.b3, self.b1]
        )

    def test_legacy_simple_keywords_keep_results_and_order(self):
        # Simple space-separated keywords are implicitly ANDed, as before
        # "python tutorial" -> only b1
        self.assert_all_entry_points("python tutorial", [self.b1])

        # "python" -> b1, b3, b4 (newest first)
        self.assert_all_entry_points("python", [self.b4, self.b3, self.b1])

    def test_invalid_expression_matches_nothing(self):
        # An invalid expression must not fall back to a lax full-text search
        bundle = self.setup_bundle(search="python and (or go)")
        self.assertEqual(self.query_count(bundle), 0)
        self.assertEqual(self.query_list(bundle), [])

    def test_invalid_expression_preview_shows_no_matches(self):
        response = self.client.get(
            reverse("linkding:bundles.preview"), {"search": "python and (or go)"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "No bookmarks match the current bundle")

    def test_invalid_expression_rejected_when_creating_bundle(self):
        response = self.client.post(
            reverse("linkding:bundles.new"),
            {"name": "Test", "search": "python and (or go)"},
        )
        self.assertEqual(response.status_code, 422)
        self.assertContains(response, "Invalid search query", status_code=422)
        # Error message includes the position of the parse error
        self.assertContains(response, "position 12", status_code=422)

    def test_invalid_expression_rejected_when_editing_bundle(self):
        bundle = self.setup_bundle(search="python")
        response = self.client.post(
            reverse("linkding:bundles.edit", args=[bundle.id]),
            {"name": "Test", "search": "python and (or go)"},
        )
        self.assertEqual(response.status_code, 422)
        self.assertContains(response, "position 12", status_code=422)

    def test_valid_expression_accepted_when_saving_bundle(self):
        response = self.client.post(
            reverse("linkding:bundles.new"),
            {"name": "Test", "search": "(python or go) and not #recruiting"},
        )
        self.assertEqual(response.status_code, 302)
        bundle = self.user.bookmarkbundle_set.get(name="Test")
        self.assertEqual(bundle.search, "(python or go) and not #recruiting")

    def authenticate_api(self):
        # Token auth avoids DRF's CSRF enforcement for session-authenticated
        # POST requests
        api_token = ApiToken(user=self.user, name="Test Token")
        api_token.save()
        self.api_auth_header = {"HTTP_AUTHORIZATION": "Token " + api_token.key}

    def test_invalid_expression_rejected_by_api(self):
        self.authenticate_api()
        response = self.client.post(
            reverse("linkding:bundle-list"),
            {"name": "Test", "search": "python and (or go)"},
            content_type="application/json",
            **self.api_auth_header,
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("position 12", response.json()["search"][0])

    def test_valid_expression_accepted_by_api(self):
        self.authenticate_api()
        response = self.client.post(
            reverse("linkding:bundle-list"),
            {"name": "Test", "search": "(python or go) and not #recruiting"},
            content_type="application/json",
            **self.api_auth_header,
        )
        self.assertEqual(response.status_code, 201)

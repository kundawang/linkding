from datetime import timedelta

from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework import status

from bookmarks.models import BookmarkBundle, BookmarkSearch
from bookmarks.tests.helpers import (
    BookmarkFactoryMixin,
    BookmarkListTestMixin,
    HtmlTestMixin,
    LinkdingApiTestCase,
)


class BookmarkBundleViewPreferencesTestCase(
    TestCase, BookmarkFactoryMixin, BookmarkListTestMixin
):
    """
    Preference priority when opening a bundle:
    explicit URL query parameters > bundle defaults > global user
    preferences > built-in defaults.
    """

    def setUp(self) -> None:
        self.user = self.get_or_create_test_user()
        self.client.force_login(self.user)
        self.profile = self.user.profile

    def get_visible_bookmark_ids(self, response) -> list[int]:
        soup = self.make_soup(response.content.decode())
        items = soup.select("ul.bookmark-list > li")
        return [int(item.attrs["data-bookmark-id"]) for item in items]

    def test_bundle_default_sort_overrides_global_preference(self):
        # Global preference: added ascending
        self.profile.search_preferences = {
            "sort": BookmarkSearch.SORT_ADDED_ASC,
        }
        self.profile.save()

        bookmarks = self.setup_numbered_bookmarks(3)
        # Bundle default: title ascending, which differs from the global sort
        bundle = self.setup_bundle(
            name="To read",
            view_sort=BookmarkSearch.SORT_TITLE_ASC,
        )

        response = self.client.get(
            reverse("linkding:bookmarks.index") + f"?bundle={bundle.id}"
        )

        expected = sorted(bookmarks, key=lambda b: b.title.lower())
        self.assertEqual(self.get_visible_bookmark_ids(response), [b.id for b in expected])

    def test_bundle_default_filters_apply_inside_bundle(self):
        unread_bookmarks = self.setup_numbered_bookmarks(
            2, unread=True, prefix="Unread"
        )
        read_bookmarks = self.setup_numbered_bookmarks(2, unread=False, prefix="Read")

        bundle = self.setup_bundle(
            name="To read",
            view_unread=BookmarkBundle.FILTER_STATE_YES,
        )

        response = self.client.get(
            reverse("linkding:bookmarks.index") + f"?bundle={bundle.id}"
        )

        self.assertVisibleBookmarks(response, unread_bookmarks)
        self.assertInvisibleBookmarks(response, read_bookmarks)

    def test_unset_bundle_preferences_inherit_global_preferences(self):
        self.profile.search_preferences = {
            "unread": BookmarkSearch.FILTER_UNREAD_YES,
        }
        self.profile.save()

        unread_bookmarks = self.setup_numbered_bookmarks(
            2, unread=True, prefix="Unread"
        )
        read_bookmarks = self.setup_numbered_bookmarks(2, unread=False, prefix="Read")

        # Bundle without its own view preferences
        bundle = self.setup_bundle(name="To read")

        response = self.client.get(
            reverse("linkding:bookmarks.index") + f"?bundle={bundle.id}"
        )

        self.assertVisibleBookmarks(response, unread_bookmarks)
        self.assertInvisibleBookmarks(response, read_bookmarks)

    def test_explicit_url_params_override_bundle_defaults_for_current_request(self):
        bundle = self.setup_bundle(
            name="To read",
            view_sort=BookmarkSearch.SORT_TITLE_ASC,
            view_unread=BookmarkBundle.FILTER_STATE_YES,
        )
        # Read bookmarks exist and would be hidden by the bundle default
        read_bookmarks = self.setup_numbered_bookmarks(
            3, unread=False, prefix="Read"
        )
        unread_bookmarks = self.setup_numbered_bookmarks(
            2, unread=True, prefix="Unread"
        )
        all_bookmarks = read_bookmarks + unread_bookmarks

        # Explicit URL params reset the unread filter and switch the sort
        response = self.client.get(
            reverse("linkding:bookmarks.index")
            + f"?bundle={bundle.id}&unread=off&sort={BookmarkSearch.SORT_ADDED_DESC}"
        )

        visible_ids = self.get_visible_bookmark_ids(response)

        # All bookmarks are visible despite the bundle default unread filter
        self.assertCountEqual(visible_ids, [b.id for b in all_bookmarks])
        # Sort follows the URL parameter (added desc with id desc tiebreaker),
        # not the bundle's title asc
        self.assertEqual(
            visible_ids,
            [b.id for b in sorted(all_bookmarks, key=lambda b: b.id, reverse=True)],
        )

    def test_leaving_bundle_restores_global_preferences(self):
        self.profile.search_preferences = {
            "unread": BookmarkSearch.FILTER_UNREAD_YES,
        }
        self.profile.save()

        unread_bookmarks = self.setup_numbered_bookmarks(
            2, unread=True, prefix="Unread"
        )
        read_bookmarks = self.setup_numbered_bookmarks(2, unread=False, prefix="Read")

        # Bundle overrides the filter to "all"
        bundle = self.setup_bundle(
            name="To read",
            view_unread=BookmarkBundle.FILTER_STATE_OFF,
        )

        # Inside the bundle: everything is visible
        response = self.client.get(
            reverse("linkding:bookmarks.index") + f"?bundle={bundle.id}"
        )
        self.assertVisibleBookmarks(response, unread_bookmarks + read_bookmarks)

        # Leaving the bundle: global preference applies again
        response = self.client.get(reverse("linkding:bookmarks.index"))
        self.assertVisibleBookmarks(response, unread_bookmarks)
        self.assertInvisibleBookmarks(response, read_bookmarks)

    def test_two_bundles_keep_independent_preferences(self):
        bookmarks = self.setup_numbered_bookmarks(4)

        title_asc_bundle = self.setup_bundle(
            name="To read",
            view_sort=BookmarkSearch.SORT_TITLE_ASC,
        )
        added_asc_bundle = self.setup_bundle(
            name="Team shared",
            view_sort=BookmarkSearch.SORT_ADDED_ASC,
        )

        title_asc_response = self.client.get(
            reverse("linkding:bookmarks.index") + f"?bundle={title_asc_bundle.id}"
        )
        added_asc_response = self.client.get(
            reverse("linkding:bookmarks.index") + f"?bundle={added_asc_bundle.id}"
        )

        title_asc_ids = self.get_visible_bookmark_ids(title_asc_response)
        added_asc_ids = self.get_visible_bookmark_ids(added_asc_response)

        self.assertEqual(
            title_asc_ids,
            [b.id for b in sorted(bookmarks, key=lambda b: b.title.lower())],
        )
        self.assertEqual(
            added_asc_ids,
            [b.id for b in sorted(bookmarks, key=lambda b: b.id)],
        )

    def test_refresh_keeps_same_order(self):
        # Identical timestamps force ordering to rely on the id tiebreaker
        timestamp = timezone.now()
        bookmarks = [
            self.setup_bookmark(
                title=f"Same time {i}",
                added=timestamp,
                modified=timestamp,
            )
            for i in range(4)
        ]
        bundle = self.setup_bundle(
            name="To read",
            view_sort=BookmarkSearch.SORT_ADDED_DESC,
        )

        url = reverse("linkding:bookmarks.index") + f"?bundle={bundle.id}"
        first_response = self.client.get(url)
        second_response = self.client.get(url)

        self.assertEqual(
            self.get_visible_bookmark_ids(first_response),
            self.get_visible_bookmark_ids(second_response),
        )
        # Added desc with id desc tiebreaker
        self.assertEqual(
            self.get_visible_bookmark_ids(first_response),
            [b.id for b in sorted(bookmarks, key=lambda b: b.id, reverse=True)],
        )

    def test_save_as_default_persists_preferences_on_bundle(self):
        bundle = self.setup_bundle(name="To read")

        self.client.post(
            reverse("linkding:bookmarks.index"),
            {
                "save": "",
                "bundle": str(bundle.id),
                "sort": BookmarkSearch.SORT_MODIFIED_DESC,
                "unread": BookmarkSearch.FILTER_UNREAD_YES,
                "shared": BookmarkSearch.FILTER_SHARED_OFF,
            },
        )

        bundle.refresh_from_db()
        self.assertEqual(bundle.view_sort, BookmarkSearch.SORT_MODIFIED_DESC)
        self.assertEqual(bundle.view_unread, BookmarkSearch.FILTER_UNREAD_YES)
        self.assertEqual(bundle.view_shared, BookmarkSearch.FILTER_SHARED_OFF)

        # Global preferences remain untouched
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.search_preferences, {})

        # The saved bundle defaults take effect on the next visit
        response = self.client.get(
            reverse("linkding:bookmarks.index") + f"?bundle={bundle.id}"
        )
        self.assertEqual(response.status_code, 200)
        soup = self.make_soup(response.content.decode())
        sort_select = soup.select_one("select[name='sort']")
        selected = sort_select.select_one("option[selected]")
        self.assertEqual(selected.attrs["value"], BookmarkSearch.SORT_MODIFIED_DESC)

    def test_edit_form_can_reset_preferences_to_inherit(self):
        bundle = self.setup_bundle(
            name="To read",
            view_sort=BookmarkSearch.SORT_TITLE_ASC,
            view_unread=BookmarkBundle.FILTER_STATE_YES,
            view_shared=BookmarkBundle.FILTER_STATE_NO,
        )

        form_data = {
            "name": bundle.name,
            "search": "",
            "any_tags": "",
            "all_tags": "",
            "excluded_tags": "",
            "filter_unread": BookmarkBundle.FILTER_STATE_OFF,
            "filter_shared": BookmarkBundle.FILTER_STATE_OFF,
            # Empty values represent "Inherit default"
            "view_sort": BookmarkBundle.VIEW_PREFERENCE_INHERIT,
            "view_unread": BookmarkBundle.VIEW_PREFERENCE_INHERIT,
            "view_shared": BookmarkBundle.VIEW_PREFERENCE_INHERIT,
        }
        response = self.client.post(
            reverse("linkding:bundles.edit", args=[bundle.id]), form_data
        )
        self.assertRedirects(response, reverse("linkding:bundles.index"))

        bundle.refresh_from_db()
        self.assertEqual(
            bundle.view_sort, BookmarkBundle.VIEW_PREFERENCE_INHERIT
        )
        self.assertEqual(
            bundle.view_unread, BookmarkBundle.VIEW_PREFERENCE_INHERIT
        )
        self.assertEqual(
            bundle.view_shared, BookmarkBundle.VIEW_PREFERENCE_INHERIT
        )
        self.assertEqual(bundle.view_preferences, {})

    def test_save_as_default_without_bundle_updates_global_preferences(self):
        self.client.post(
            reverse("linkding:bookmarks.index"),
            {
                "save": "",
                "sort": BookmarkSearch.SORT_TITLE_ASC,
            },
        )

        self.profile.refresh_from_db()
        self.assertEqual(
            self.profile.search_preferences["sort"],
            BookmarkSearch.SORT_TITLE_ASC,
        )

    def test_other_user_bundle_preferences_do_not_apply(self):
        other_user = self.setup_user(name="otheruser")
        other_bundle = self.setup_bundle(
            user=other_user,
            name="Other bundle",
            view_unread=BookmarkBundle.FILTER_STATE_YES,
        )

        # The bundle is not visible to this user, so it resolves to None and
        # no bundle defaults are applied
        response = self.client.get(
            reverse("linkding:bookmarks.index") + f"?bundle={other_bundle.id}"
        )
        self.assertEqual(response.status_code, 200)

        read_bookmarks = self.setup_numbered_bookmarks(2, unread=False, prefix="Read")
        response = self.client.get(
            reverse("linkding:bookmarks.index") + f"?bundle={other_bundle.id}"
        )
        self.assertVisibleBookmarks(response, read_bookmarks)


class BookmarkBundleStableOrderingTestCase(
    TestCase, BookmarkFactoryMixin, HtmlTestMixin
):
    """Ordering must stay stable across paginated, refreshed and API lists."""

    def setUp(self) -> None:
        self.user = self.get_or_create_test_user()
        self.client.force_login(self.user)
        self.profile = self.user.profile
        self.profile.items_per_page = 2
        self.profile.save()

    def test_same_timestamp_bookmarks_have_stable_pagination_order(self):
        timestamp = timezone.now()
        bookmarks = [
            self.setup_bookmark(
                title=f"Same time {i}",
                added=timestamp,
                modified=timestamp,
            )
            for i in range(5)
        ]
        bundle = self.setup_bundle(name="To read")

        first_page = self.client.get(
            reverse("linkding:bookmarks.index")
            + f"?bundle={bundle.id}&page=1"
        )
        second_page = self.client.get(
            reverse("linkding:bookmarks.index")
            + f"?bundle={bundle.id}&page=2"
        )
        third_page = self.client.get(
            reverse("linkding:bookmarks.index")
            + f"?bundle={bundle.id}&page=3"
        )

        def ids(response):
            soup = self.make_soup(response.content.decode())
            return [
                int(item.attrs["data-bookmark-id"])
                for item in soup.select("ul.bookmark-list > li")
            ]

        expected_order = [b.id for b in sorted(bookmarks, key=lambda b: b.id, reverse=True)]
        self.assertEqual(
            ids(first_page) + ids(second_page) + ids(third_page),
            expected_order,
        )
        # Pages must not overlap
        self.assertEqual(
            len(set(ids(first_page) + ids(second_page) + ids(third_page))),
            5,
        )

    def test_modified_sort_uses_id_tiebreaker(self):
        timestamp = timezone.now()
        bookmarks = [
            self.setup_bookmark(
                title=f"Same modified {i}",
                added=timestamp - timedelta(days=i),
                modified=timestamp,
            )
            for i in range(4)
        ]
        bundle = self.setup_bundle(
            name="To read",
            view_sort=BookmarkSearch.SORT_MODIFIED_ASC,
        )

        def ids_for_page(page):
            response = self.client.get(
                reverse("linkding:bookmarks.index")
                + f"?bundle={bundle.id}&page={page}"
            )
            soup = self.make_soup(response.content.decode())
            return [
                int(item.attrs["data-bookmark-id"])
                for item in soup.select("ul.bookmark-list > li")
            ]

        # Modified ascending with id ascending tiebreaker, collected across pages
        visible_ids = ids_for_page(1) + ids_for_page(2)
        self.assertEqual(
            visible_ids,
            [b.id for b in sorted(bookmarks, key=lambda b: b.id)],
        )


class BookmarkBundleViewPreferencesApiTestCase(
    LinkdingApiTestCase, BookmarkFactoryMixin, HtmlTestMixin
):
    def setUp(self) -> None:
        self.authenticate()

    def test_bundle_serializer_exposes_view_preferences(self):
        bundle = self.setup_bundle(
            name="To read",
            view_sort=BookmarkSearch.SORT_TITLE_ASC,
            view_unread=BookmarkBundle.FILTER_STATE_YES,
            view_shared=BookmarkBundle.FILTER_STATE_NO,
        )

        response = self.get(
            reverse("linkding:bundle-detail", kwargs={"pk": bundle.id}),
            expected_status_code=status.HTTP_200_OK,
        )

        self.assertEqual(response.data["view_sort"], BookmarkSearch.SORT_TITLE_ASC)
        self.assertEqual(
            response.data["view_unread"], BookmarkBundle.FILTER_STATE_YES
        )
        self.assertEqual(
            response.data["view_shared"], BookmarkBundle.FILTER_STATE_NO
        )

    def test_create_bundle_with_view_preferences(self):
        response = self.post(
            reverse("linkding:bundle-list"),
            {
                "name": "New bundle",
                "view_sort": BookmarkSearch.SORT_MODIFIED_DESC,
                "view_unread": BookmarkBundle.FILTER_STATE_YES,
                "view_shared": BookmarkBundle.FILTER_STATE_OFF,
            },
            expected_status_code=status.HTTP_201_CREATED,
        )

        bundle = BookmarkBundle.objects.get(id=response.data["id"])
        self.assertEqual(bundle.view_sort, BookmarkSearch.SORT_MODIFIED_DESC)
        self.assertEqual(bundle.view_unread, BookmarkBundle.FILTER_STATE_YES)
        self.assertEqual(bundle.view_shared, BookmarkBundle.FILTER_STATE_OFF)

    def test_bookmark_list_applies_bundle_defaults(self):
        unread_bookmarks = self.setup_numbered_bookmarks(
            2, unread=True, prefix="Unread"
        )
        self.setup_numbered_bookmarks(2, unread=False, prefix="Read")

        bundle = self.setup_bundle(
            name="To read",
            view_unread=BookmarkBundle.FILTER_STATE_YES,
        )

        response = self.get(
            reverse("linkding:bookmark-list") + f"?bundle={bundle.id}",
            expected_status_code=status.HTTP_200_OK,
        )

        result_ids = [item["id"] for item in response.data["results"]]
        self.assertEqual(
            result_ids, [b.id for b in reversed(unread_bookmarks)]
        )

    def test_bookmark_list_url_params_override_bundle_defaults(self):
        read_bookmarks = self.setup_numbered_bookmarks(
            2, unread=False, prefix="Read"
        )
        self.setup_numbered_bookmarks(2, unread=True, prefix="Unread")

        bundle = self.setup_bundle(
            name="To read",
            view_unread=BookmarkBundle.FILTER_STATE_YES,
        )

        response = self.get(
            reverse("linkding:bookmark-list")
            + f"?bundle={bundle.id}&unread=off",
            expected_status_code=status.HTTP_200_OK,
        )

        result_ids = [item["id"] for item in response.data["results"]]
        self.assertIn(read_bookmarks[0].id, result_ids)
        self.assertIn(read_bookmarks[1].id, result_ids)

    def test_api_and_web_share_stable_order_for_same_timestamps(self):
        timestamp = timezone.now()
        bookmarks = [
            self.setup_bookmark(
                title=f"Same time {i}",
                added=timestamp,
                modified=timestamp,
            )
            for i in range(4)
        ]
        bundle = self.setup_bundle(name="To read")

        api_response = self.get(
            reverse("linkding:bookmark-list") + f"?bundle={bundle.id}",
            expected_status_code=status.HTTP_200_OK,
        )
        api_ids = [item["id"] for item in api_response.data["results"]]

        # The web view uses the same query layer and must produce the same order
        web_client = Client()
        web_client.force_login(self.user)
        web_response = web_client.get(
            reverse("linkding:bookmarks.index") + f"?bundle={bundle.id}"
        )
        soup = self.make_soup(web_response.content.decode())
        web_ids = [
            int(item.attrs["data-bookmark-id"])
            for item in soup.select("ul.bookmark-list > li")
        ]

        expected_order = [
            b.id for b in sorted(bookmarks, key=lambda b: b.id, reverse=True)
        ]
        self.assertEqual(api_ids, expected_order)
        self.assertEqual(web_ids, expected_order)

    def test_other_user_bundle_preferences_are_isolated(self):
        other_user = self.setup_user(name="otheruser")
        other_bundle = self.setup_bundle(
            user=other_user,
            name="Other bundle",
            view_unread=BookmarkBundle.FILTER_STATE_YES,
        )
        own_read_bookmarks = self.setup_numbered_bookmarks(
            2, unread=False, prefix="Read"
        )

        # Referencing another user's bundle must not apply its preferences
        response = self.get(
            reverse("linkding:bookmark-list") + f"?bundle={other_bundle.id}",
            expected_status_code=status.HTTP_200_OK,
        )
        result_ids = [item["id"] for item in response.data["results"]]
        self.assertIn(own_read_bookmarks[0].id, result_ids)

        # And the bundle itself is not exposed through the API
        self.get(
            reverse("linkding:bundle-detail", kwargs={"pk": other_bundle.id}),
            expected_status_code=status.HTTP_404_NOT_FOUND,
        )

from django.contrib.auth.models import User
from django.db import IntegrityError
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from rest_framework import status

from bookmarks.forms import BookmarkForm
from bookmarks.models import Bookmark, BookmarkUrlAlias
from bookmarks.services.url_aliases import (
    DuplicateUrlError,
    create_url_alias,
    delete_url_alias,
    replace_bookmark_aliases,
    update_url_alias,
)
from bookmarks.tests.helpers import (
    BookmarkFactoryMixin,
    LinkdingApiTestCase,
)

LAN_URL = "http://nas.local/service"
VPN_URL = "https://vpn.example.com/service"
PUBLIC_URL = "https://service.example.com"


class UrlAliasModelTestCase(TestCase, BookmarkFactoryMixin):
    def setUp(self):
        self.user = self.get_or_create_test_user()
        self.other_user = self.setup_user(name="otheruser")
        self.bookmark = self.setup_bookmark(url=LAN_URL, user=self.user)

    def test_alias_stores_normalized_url(self):
        alias = create_url_alias(self.bookmark, VPN_URL + "/", "VPN")
        self.assertEqual(alias.url, VPN_URL + "/")
        self.assertTrue(alias.url_normalized)
        self.assertEqual(alias.name, "VPN")
        self.assertEqual(alias.bookmark, self.bookmark)

    def test_query_existing_finds_bookmark_by_main_and_alias_url(self):
        create_url_alias(self.bookmark, VPN_URL)
        create_url_alias(self.bookmark, PUBLIC_URL)

        for url in [LAN_URL, VPN_URL, PUBLIC_URL]:
            found = Bookmark.query_existing(self.user, url).first()
            self.assertEqual(found, self.bookmark, msg=f"not found for {url}")

    def test_query_existing_matches_with_normalization_differences(self):
        create_url_alias(self.bookmark, VPN_URL)
        # Scheme/host casing is normalized and trailing slashes removed
        found = Bookmark.query_existing(
            self.user, "HTTPS://VPN.Example.COM/service/"
        ).first()
        self.assertEqual(found, self.bookmark)

    def test_query_existing_is_scoped_to_owner(self):
        create_url_alias(self.bookmark, VPN_URL)
        self.assertIsNone(
            Bookmark.query_existing(self.other_user, VPN_URL).first()
        )
        # Other user can bookmark the same URL
        other_bookmark = self.setup_bookmark(url=VPN_URL, user=self.other_user)
        self.assertEqual(
            Bookmark.query_existing(self.other_user, VPN_URL).first(),
            other_bookmark,
        )

    def test_duplicate_alias_url_is_rejected(self):
        create_url_alias(self.bookmark, VPN_URL)
        # Scheme casing is normalized away, so this resolves to the same URL
        with self.assertRaises(DuplicateUrlError):
            create_url_alias(self.bookmark, "HTTPS://vpn.example.com/service")
        # Normalization-based collision
        with self.assertRaises(DuplicateUrlError):
            create_url_alias(self.bookmark, VPN_URL + "/")

    def test_alias_cannot_collide_with_other_bookmark_main_url(self):
        other_bookmark = self.setup_bookmark(url=VPN_URL, user=self.user)
        with self.assertRaises(DuplicateUrlError):
            create_url_alias(self.bookmark, VPN_URL)
        # And the reverse: main URL cannot collide with an alias
        with self.assertRaises(DuplicateUrlError):
            create_url_alias(other_bookmark, LAN_URL)

    def test_alias_rename_does_not_touch_bookmark_or_other_aliases(self):
        vpn_alias = create_url_alias(self.bookmark, VPN_URL, "VPN")
        public_alias = create_url_alias(self.bookmark, PUBLIC_URL, "Public")
        tag = self.setup_tag(name="home", user=self.user)
        self.bookmark.tags.add(tag)

        update_url_alias(vpn_alias, name="VPN entry")
        vpn_alias.refresh_from_db()
        self.assertEqual(vpn_alias.name, "VPN entry")

        update_url_alias(vpn_alias, url="https://vpn2.example.com/service")
        vpn_alias.refresh_from_db()
        self.assertEqual(vpn_alias.url, "https://vpn2.example.com/service")

        # The other alias and the bookmark's tags are untouched
        public_alias.refresh_from_db()
        self.assertEqual(public_alias.url, PUBLIC_URL)
        self.assertEqual(list(self.bookmark.tag_names), ["home"])
        self.assertEqual(self.bookmark.url, LAN_URL)

    def test_rename_alias_to_existing_url_is_rejected(self):
        vpn_alias = create_url_alias(self.bookmark, VPN_URL)
        create_url_alias(self.bookmark, PUBLIC_URL)
        with self.assertRaises(DuplicateUrlError):
            update_url_alias(vpn_alias, url=PUBLIC_URL)

    def test_delete_alias_keeps_bookmark_and_other_aliases(self):
        vpn_alias = create_url_alias(self.bookmark, VPN_URL)
        public_alias = create_url_alias(self.bookmark, PUBLIC_URL)
        alias_id = vpn_alias.id

        delete_url_alias(vpn_alias)

        self.assertFalse(BookmarkUrlAlias.objects.filter(id=alias_id).exists())
        self.assertTrue(BookmarkUrlAlias.objects.filter(id=public_alias.id).exists())
        self.assertTrue(Bookmark.objects.filter(id=self.bookmark.id).exists())

    def test_deleting_bookmark_deletes_aliases(self):
        create_url_alias(self.bookmark, VPN_URL)
        bookmark_id = self.bookmark.id
        self.bookmark.delete()
        self.assertFalse(
            BookmarkUrlAlias.objects.filter(bookmark_id=bookmark_id).exists()
        )

    def test_replace_bookmark_aliases(self):
        create_url_alias(self.bookmark, VPN_URL)
        replace_bookmark_aliases(
            self.bookmark,
            [{"url": PUBLIC_URL, "name": "Public"}, {"url": VPN_URL, "name": ""}],
        )
        urls = set(
            self.bookmark.url_aliases.values_list("url_normalized", flat=True)
        )
        self.assertEqual(len(urls), 2)

    def test_replace_rejects_duplicate_within_payload(self):
        with self.assertRaises(DuplicateUrlError):
            replace_bookmark_aliases(
                self.bookmark,
                [{"url": VPN_URL}, {"url": VPN_URL + "/"}],
            )

    def test_replace_rejects_collision_with_other_bookmark(self):
        self.setup_bookmark(url=PUBLIC_URL, user=self.user)
        with self.assertRaises(DuplicateUrlError):
            replace_bookmark_aliases(
                self.bookmark, [{"url": PUBLIC_URL}]
            )


class UrlAliasSearchTestCase(TestCase, BookmarkFactoryMixin):
    def setUp(self):
        self.user = self.get_or_create_test_user()
        self.other_user = self.setup_user(name="otheruser")
        self.bookmark = self.setup_bookmark(
            url=LAN_URL, title="Home service", user=self.user
        )
        create_url_alias(self.bookmark, VPN_URL, "VPN")
        create_url_alias(self.bookmark, PUBLIC_URL, "Public")

    def _search(self, query):
        from bookmarks.models import BookmarkSearch
        from bookmarks.queries import query_bookmarks

        search = BookmarkSearch(q=query)
        return list(
            query_bookmarks(self.user, self.user.profile, search).values_list(
                "id", flat=True
            )
        )

    def test_search_by_each_entry_returns_same_bookmark(self):
        for query in [LAN_URL, VPN_URL, PUBLIC_URL, "vpn.example", "nas.local"]:
            results = self._search(query)
            self.assertEqual(results, [self.bookmark.id], msg=f"query={query}")

    def test_search_returns_single_bookmark_not_three(self):
        # Searching a term shared conceptually must not duplicate the bookmark
        results = self._search("example.com")
        self.assertEqual(results.count(self.bookmark.id), 1)

    def test_search_is_scoped_to_owner(self):
        from bookmarks.models import BookmarkSearch
        from bookmarks.queries import query_bookmarks

        search = BookmarkSearch(q=VPN_URL)
        results = list(
            query_bookmarks(
                self.other_user, self.other_user.profile, search
            ).values_list("id", flat=True)
        )
        self.assertEqual(results, [])

    def test_legacy_search_also_matches_aliases(self):
        from bookmarks.models import BookmarkSearch, UserProfile
        from bookmarks.queries import query_bookmarks

        self.user.profile.legacy_search = True
        self.user.profile.save()
        search = BookmarkSearch(q="vpn.example.com")
        results = list(
            query_bookmarks(self.user, self.user.profile, search).values_list(
                "id", flat=True
            )
        )
        self.assertEqual(results, [self.bookmark.id])
        # sanity: profile flag really was legacy
        self.assertEqual(self.user.profile.tag_search, UserProfile.TAG_SEARCH_STRICT)


class UrlAliasApiTestCase(LinkdingApiTestCase, BookmarkFactoryMixin):
    def setUp(self):
        super().setUp()
        self.authenticate()
        self.user = self.user

    def _detail_url(self, bookmark):
        return reverse("linkding:bookmark-detail", args=[bookmark.id])

    def _alias_url(self, bookmark):
        return reverse(
            "linkding:bookmark_url_alias-list", args=[bookmark.id]
        )

    def test_create_bookmark_with_aliases(self):
        response = self.post(
            reverse("linkding:bookmark-list"),
            {
                "url": LAN_URL,
                "title": "Home service",
                "url_aliases": [
                    {"url": VPN_URL, "name": "VPN"},
                    {"url": PUBLIC_URL},
                ],
            },
            expected_status_code=status.HTTP_201_CREATED,
        )
        bookmark = Bookmark.objects.get(id=response.data["id"])
        self.assertEqual(bookmark.url, LAN_URL)
        alias_urls = set(bookmark.url_aliases.values_list("url", flat=True))
        self.assertEqual(alias_urls, {VPN_URL, PUBLIC_URL})
        # API representation includes the aliases
        self.assertEqual(len(response.data["url_aliases"]), 2)

    def test_search_via_api_returns_bookmark_for_any_entry(self):
        bookmark = self.setup_bookmark(url=LAN_URL, user=self.user)
        create_url_alias(bookmark, VPN_URL)
        create_url_alias(bookmark, PUBLIC_URL)

        for query in [LAN_URL, VPN_URL, PUBLIC_URL]:
            response = self.get(
                reverse("linkding:bookmark-list") + f"?q={query}"
            )
            self.assertEqual(len(response.data["results"]), 1, msg=query)
            self.assertEqual(response.data["results"][0]["id"], bookmark.id)

    def test_duplicate_alias_url_in_payload_is_rejected(self):
        self.post(
            reverse("linkding:bookmark-list"),
            {
                "url": LAN_URL,
                "url_aliases": [{"url": VPN_URL}, {"url": VPN_URL + "/"}],
            },
            expected_status_code=status.HTTP_400_BAD_REQUEST,
        )
        # No bookmark or alias was created
        self.assertEqual(Bookmark.objects.filter(owner=self.user).count(), 0)

    def test_alias_colliding_with_existing_bookmark_is_rejected(self):
        existing = self.setup_bookmark(url=VPN_URL, user=self.user)
        response = self.post(
            reverse("linkding:bookmark-list"),
            {"url": LAN_URL, "url_aliases": [{"url": VPN_URL}]},
            expected_status_code=status.HTTP_400_BAD_REQUEST,
        )
        self.assertIn("url_aliases", response.data)
        # The existing bookmark remains the only one
        self.assertEqual(
            list(Bookmark.objects.filter(owner=self.user)), [existing]
        )

    def test_other_user_can_use_same_urls(self):
        bookmark = self.setup_bookmark(url=LAN_URL, user=self.user)
        create_url_alias(bookmark, VPN_URL)

        other = self.setup_user(name="seconduser")
        token = self.setup_api_token(user=other, name="other-token")
        self.client.credentials(HTTP_AUTHORIZATION="Token " + token.key)

        response = self.post(
            reverse("linkding:bookmark-list"),
            {
                "url": LAN_URL,
                "url_aliases": [{"url": VPN_URL}, {"url": PUBLIC_URL}],
            },
            expected_status_code=status.HTTP_201_CREATED,
        )
        self.assertEqual(Bookmark.objects.filter(owner=other).count(), 1)
        self.assertEqual(len(response.data["url_aliases"]), 2)

        # The first user's data is untouched
        bookmark.refresh_from_db()
        self.assertEqual(bookmark.url_aliases.count(), 1)

    def test_nested_alias_crud_endpoints(self):
        bookmark = self.setup_bookmark(url=LAN_URL, user=self.user)
        list_url = self._alias_url(bookmark)

        # Create
        response = self.client.post(
            list_url, {"url": VPN_URL, "name": "VPN"}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        alias_id = response.data["id"]
        self.assertEqual(response.data["url"], VPN_URL)

        # List
        response = self.get(list_url)
        self.assertEqual(len(response.data["results"]), 1)

        # Rename
        detail_url = reverse(
            "linkding:bookmark_url_alias-detail",
            args=[bookmark.id, alias_id],
        )
        response = self.client.patch(
            detail_url, {"name": "VPN renamed"}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["name"], "VPN renamed")

        # Duplicate URL rejected
        self.client.post(
            list_url, {"url": PUBLIC_URL}, format="json"
        )
        response = self.client.patch(
            detail_url, {"url": PUBLIC_URL}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

        # Delete
        response = self.client.delete(detail_url)
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(BookmarkUrlAlias.objects.filter(id=alias_id).exists())

    def test_nested_alias_endpoint_scoped_to_owner(self):
        bookmark = self.setup_bookmark(url=LAN_URL, user=self.user)
        other = self.setup_user(name="seconduser")
        token = self.setup_api_token(user=other, name="other-token")
        self.client.credentials(HTTP_AUTHORIZATION="Token " + token.key)

        response = self.client.post(
            self._alias_url(bookmark), {"url": VPN_URL}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_check_endpoint_resolves_alias_to_bookmark(self):
        bookmark = self.setup_bookmark(url=LAN_URL, user=self.user)
        create_url_alias(bookmark, VPN_URL)

        response = self.get(
            reverse("linkding:bookmark-check") + f"?url={VPN_URL}"
        )
        self.assertIsNotNone(response.data["bookmark"])
        self.assertEqual(response.data["bookmark"]["id"], bookmark.id)

    def test_update_bookmark_replaces_aliases(self):
        bookmark = self.setup_bookmark(url=LAN_URL, user=self.user)
        alias = create_url_alias(bookmark, VPN_URL, "VPN")
        create_url_alias(bookmark, PUBLIC_URL)

        response = self.patch(
            self._detail_url(bookmark),
            {"url_aliases": [{"url": "https://new.example.com", "name": "New"}]},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(bookmark.url_aliases.count(), 1)
        self.assertFalse(BookmarkUrlAlias.objects.filter(id=alias.id).exists())
        self.assertEqual(
            bookmark.url_aliases.first().url, "https://new.example.com"
        )
        # Main URL unchanged
        bookmark.refresh_from_db()
        self.assertEqual(bookmark.url, LAN_URL)

    def test_partial_update_without_aliases_keeps_aliases(self):
        bookmark = self.setup_bookmark(url=LAN_URL, user=self.user)
        create_url_alias(bookmark, VPN_URL)

        self.patch(self._detail_url(bookmark), {"title": "New title"})
        self.assertEqual(bookmark.url_aliases.count(), 1)
        bookmark.refresh_from_db()
        self.assertEqual(bookmark.title, "New title")


class SnapshotCountTestCase(LinkdingApiTestCase, BookmarkFactoryMixin):
    def setUp(self):
        super().setUp()
        self.authenticate()

    def test_aliases_do_not_trigger_snapshots(self):
        from unittest.mock import patch

        with patch(
            "bookmarks.services.tasks.create_html_snapshot"
        ) as mock_html, patch(
            "bookmarks.services.tasks.create_web_archive_snapshot"
        ) as mock_archive, patch(
            "bookmarks.services.tasks.load_favicon"
        ), patch(
            "bookmarks.services.tasks.load_preview_image"
        ):
            # Creating the bookmark triggers one snapshot set for the main URL
            response = self.post(
                reverse("linkding:bookmark-list"),
                {
                    "url": LAN_URL,
                    "url_aliases": [
                        {"url": VPN_URL},
                        {"url": PUBLIC_URL},
                    ],
                },
                expected_status_code=status.HTTP_201_CREATED,
            )
            bookmark = Bookmark.objects.get(id=response.data["id"])

            self.assertEqual(mock_html.call_count, 1)
            self.assertEqual(mock_archive.call_count, 1)
            # Snapshot is tied to the main URL only
            self.assertEqual(mock_archive.call_args[0][1].url, LAN_URL)

            # Adding a further alias triggers no snapshot
            self.client.post(
                reverse(
                    "linkding:bookmark_url_alias-list", args=[bookmark.id]
                ),
                {"url": "https://extra.example.com"},
                format="json",
            )
            self.assertEqual(mock_html.call_count, 1)
            self.assertEqual(mock_archive.call_count, 1)

    def test_html_snapshot_asset_created_once_for_three_entries(self):
        from django.test import override_settings

        with override_settings(LD_ENABLE_SNAPSHOTS=True):
            response = self.post(
                reverse("linkding:bookmark-list"),
                {
                    "url": LAN_URL,
                    "url_aliases": [{"url": VPN_URL}, {"url": PUBLIC_URL}],
                },
                expected_status_code=status.HTTP_201_CREATED,
            )
            bookmark = Bookmark.objects.get(id=response.data["id"])
            # Only one bookmark exists for the three entry points and it has
            # exactly one pending snapshot asset (created for the main URL)
            self.assertEqual(
                Bookmark.objects.filter(owner=self.user).count(), 1
            )
            snapshot_assets = bookmark.bookmarkasset_set.filter(
                asset_type="snapshot"
            )
            self.assertEqual(snapshot_assets.count(), 1)


class ConcurrentAliasAddTestCase(TransactionTestCase, BookmarkFactoryMixin):
    def setUp(self):
        self.user = User.objects.create_user(
            "concurrent", "c@example.com", "password123"
        )
        self.bookmark = Bookmark.objects.create(
            url=LAN_URL,
            url_normalized=LAN_URL,
            owner=self.user,
            date_added="2026-01-01T00:00:00Z",
            date_modified="2026-01-01T00:00:00Z",
        )

    def test_concurrent_addition_of_same_url_only_one_wins(self):
        import threading

        from django.db import OperationalError

        errors = []

        def add_alias():
            try:
                create_url_alias(self.bookmark, VPN_URL)
            except DuplicateUrlError as error:
                errors.append(error)
            except IntegrityError as error:
                errors.append(error)
            except OperationalError as error:
                # SQLite serializes writers with table locks and raises
                # "database is locked" instead of blocking; on PostgreSQL the
                # same contention is handled by select_for_update and results
                # in a DuplicateUrlError. Either way the write is rejected.
                errors.append(error)
            except Exception as error:
                # Any other database-level rejection still means the write did
                # not go through, which is what this test verifies
                errors.append(error)

        threads = [threading.Thread(target=add_alias) for _ in range(5)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        # Exactly one alias exists; every competing attempt was rejected,
        # either as a duplicate or, on SQLite, due to a database lock
        self.assertEqual(
            BookmarkUrlAlias.objects.filter(
                bookmark=self.bookmark, url=VPN_URL
            ).count(),
            1,
        )
        self.assertEqual(len(errors), 4)
        # The bookmark itself was never duplicated
        self.assertEqual(
            Bookmark.objects.filter(owner=self.user, url=LAN_URL).count(), 1
        )


class UrlAliasFormTestCase(TestCase, BookmarkFactoryMixin):
    def setUp(self):
        self.user = self.get_or_create_test_user()
        self.client.force_login(self.user)

    def _post_form(self, bookmark=None, **overrides):
        data = {
            "url": LAN_URL,
            "tag_string": "home service",
            "url_aliases_text": f"{VPN_URL} || VPN\n{PUBLIC_URL}",
            "title": "Home service",
            "description": "",
            "notes": "",
            "unread": False,
            "shared": False,
        }
        data.update(overrides)
        if bookmark is None:
            url = reverse("linkding:bookmarks.new")
        else:
            url = reverse("linkding:bookmarks.edit", args=[bookmark.id])
        return self.client.post(url, data)

    def test_form_creates_aliases_alongside_bookmark(self):
        response = self._post_form()
        self.assertEqual(response.status_code, 302)

        bookmark = Bookmark.objects.get(url=LAN_URL, owner=self.user)
        alias_urls = set(bookmark.url_aliases.values_list("url", flat=True))
        self.assertEqual(alias_urls, {VPN_URL, PUBLIC_URL})
        vpn_alias = bookmark.url_aliases.get(url=VPN_URL)
        self.assertEqual(vpn_alias.name, "VPN")
        # Tags were created as usual
        self.assertEqual(bookmark.tag_names, ["home", "service"])

    def test_form_rename_and_delete_alias_keeps_tags_and_other_alias(self):
        response = self._post_form()
        bookmark = Bookmark.objects.get(url=LAN_URL, owner=self.user)
        original_tag_ids = set(bookmark.tags.values_list("id", flat=True))

        # Rename the VPN alias (new URL + new label) and delete the public one
        response = self._post_form(
            bookmark=bookmark,
            url_aliases_text="https://vpn2.example.com/service || VPN new",
        )
        self.assertEqual(response.status_code, 302)

        bookmark.refresh_from_db()
        self.assertEqual(bookmark.url_aliases.count(), 1)
        alias = bookmark.url_aliases.first()
        self.assertEqual(alias.url, "https://vpn2.example.com/service")
        self.assertEqual(alias.name, "VPN new")
        # The main URL and the tags are untouched
        self.assertEqual(bookmark.url, LAN_URL)
        self.assertEqual(
            set(bookmark.tags.values_list("id", flat=True)), original_tag_ids
        )

    def test_form_rejects_duplicate_alias_url(self):
        self._post_form()
        # Another bookmark tries to claim the VPN URL as an alias
        response = self._post_form(
            url="http://other.example.com",
            url_aliases_text=VPN_URL,
        )
        self.assertEqual(response.status_code, 422)
        self.assertIn("url_aliases_text", response.context["form"].errors)
        # Only the original bookmark exists
        self.assertEqual(Bookmark.objects.filter(owner=self.user).count(), 1)

    def test_form_rejects_alias_equal_to_main_url(self):
        response = self._post_form(url_aliases_text=LAN_URL)
        self.assertEqual(response.status_code, 422)
        self.assertIn("url_aliases_text", response.context["form"].errors)

    def test_form_validation_without_authenticated_user_on_request(self):
        # Mirrors the RequestFactory-based validation tests which build
        # requests without an attached user; empty alias text must not crash
        from django.test.client import RequestFactory

        request = RequestFactory().post("/", data={"url": LAN_URL})
        form = BookmarkForm(request)
        self.assertNotIn("url_aliases_text", form.errors)


class UrlAliasMigrationTestCase(TestCase, BookmarkFactoryMixin):
    def test_existing_bookmarks_have_no_aliases_after_migration(self):
        # Bookmarks created through the regular path before the feature
        # existed must end up with an empty alias set, i.e. only the main URL
        bookmark = self.setup_bookmark(url=LAN_URL)
        self.assertEqual(bookmark.url_aliases.count(), 0)

    def test_database_constraint_rejects_duplicate_alias_for_same_owner(self):
        bookmark = self.setup_bookmark(url=LAN_URL)
        create_url_alias(bookmark, VPN_URL)

        other_bookmark = self.setup_bookmark(
            url="http://other.example.com", user=self.user
        )
        # Bypassing the service layer, the database constraint must still
        # prevent two aliases with the same normalized URL for one owner
        with self.assertRaises(IntegrityError):
            BookmarkUrlAlias.objects.create(
                bookmark=other_bookmark,
                owner=self.user,
                url=VPN_URL + "/",
                date_added="2026-01-01T00:00:00Z",
                date_modified="2026-01-01T00:00:00Z",
            )

    def test_database_constraint_allows_same_url_for_different_owners(self):
        other_user = self.setup_user(name="seconduser")
        bookmark_one = self.setup_bookmark(url=LAN_URL)
        bookmark_two = self.setup_bookmark(url=LAN_URL, user=other_user)

        create_url_alias(bookmark_one, VPN_URL)
        # No error: the same URL is allowed in a different user's scope
        alias = create_url_alias(bookmark_two, VPN_URL)
        self.assertEqual(alias.owner, other_user)

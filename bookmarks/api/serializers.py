from django.db.models import prefetch_related_objects
from django.templatetags.static import static
from rest_framework import serializers
from rest_framework.serializers import ListSerializer

from bookmarks.models import (
    Bookmark,
    BookmarkAsset,
    BookmarkBundle,
    BookmarkUrlAlias,
    Tag,
    UserProfile,
    build_tag_string,
)
from bookmarks.services import bookmarks, bundles
from bookmarks.services.tags import get_or_create_tag
from bookmarks.services.url_aliases import DuplicateUrlError, replace_bookmark_aliases
from bookmarks.services.wayback import generate_fallback_webarchive_url
from bookmarks.utils import app_version, normalize_url


class TagListField(serializers.ListField):
    child = serializers.CharField()


class BookmarkListSerializer(ListSerializer):
    def to_representation(self, data):
        # Prefetch nested relations to avoid n+1 queries
        prefetch_related_objects(data, "tags")
        prefetch_related_objects(data, "url_aliases")

        return super().to_representation(data)


class EmtpyField(serializers.ReadOnlyField):
    def to_representation(self, value):
        return None


class BookmarkUrlAliasSerializer(serializers.ModelSerializer):
    class Meta:
        model = BookmarkUrlAlias
        fields = ["id", "url", "name", "date_added", "date_modified"]
        read_only_fields = ["id", "date_added", "date_modified"]


class BookmarkBundleSerializer(serializers.ModelSerializer):
    class Meta:
        model = BookmarkBundle
        fields = [
            "id",
            "name",
            "search",
            "any_tags",
            "all_tags",
            "excluded_tags",
            "filter_unread",
            "filter_shared",
            "order",
            "date_created",
            "date_modified",
        ]
        read_only_fields = [
            "id",
            "date_created",
            "date_modified",
        ]

    def create(self, validated_data):
        bundle = BookmarkBundle(**validated_data)
        bundle.order = validated_data.get("order", None)
        return bundles.create_bundle(bundle, self.context["user"])


class BookmarkSerializer(serializers.ModelSerializer):
    class Meta:
        model = Bookmark
        fields = [
            "id",
            "url",
            "title",
            "description",
            "notes",
            "web_archive_snapshot_url",
            "favicon_url",
            "preview_image_url",
            "is_archived",
            "unread",
            "shared",
            "tag_names",
            "date_added",
            "date_modified",
            "website_title",
            "website_description",
            "url_aliases",
        ]
        read_only_fields = [
            "web_archive_snapshot_url",
            "favicon_url",
            "preview_image_url",
            "tag_names",
            "website_title",
            "website_description",
        ]
        list_serializer_class = BookmarkListSerializer

    # Custom tag_names field to allow passing a list of tag names to create/update
    tag_names = TagListField(required=False)
    # Writable list of additional URLs for the bookmark. The main "url" field
    # keeps its existing API and snapshot semantics.
    url_aliases = BookmarkUrlAliasSerializer(many=True, required=False)
    # Custom fields to generate URLs for favicon, preview image, and web archive snapshot
    favicon_url = serializers.SerializerMethodField()
    preview_image_url = serializers.SerializerMethodField()
    web_archive_snapshot_url = serializers.SerializerMethodField()
    # Add dummy website title and description fields for backwards compatibility but keep them empty
    website_title = EmtpyField()
    website_description = EmtpyField()
    # these are optional
    date_added = serializers.DateTimeField(required=False)
    date_modified = serializers.DateTimeField(required=False)

    def get_favicon_url(self, obj: Bookmark):
        if not obj.favicon_file:
            return None
        request = self.context.get("request")
        favicon_file_path = static(obj.favicon_file)
        favicon_url = request.build_absolute_uri(favicon_file_path)
        return favicon_url

    def get_preview_image_url(self, obj: Bookmark):
        if not obj.preview_image_file:
            return None
        request = self.context.get("request")
        preview_image_file_path = static(obj.preview_image_file)
        preview_image_url = request.build_absolute_uri(preview_image_file_path)
        return preview_image_url

    def get_web_archive_snapshot_url(self, obj: Bookmark):
        if obj.web_archive_snapshot_url:
            return obj.web_archive_snapshot_url

        return generate_fallback_webarchive_url(obj.url, obj.date_added)

    def create(self, validated_data):
        tag_names = validated_data.pop("tag_names", [])
        tag_string = build_tag_string(tag_names)
        url_aliases = validated_data.pop("url_aliases", [])
        bookmark = Bookmark(**validated_data)

        disable_scraping = self.context.get("disable_scraping", False)
        disable_html_snapshot = self.context.get("disable_html_snapshot", False)

        # If the main URL already points to an existing bookmark, the service
        # merges the incoming data into it. In that case do not replace its
        # aliases, as that would drop URLs the user already stored.
        is_merge = Bookmark.query_existing(
            self.context["user"], bookmark.url
        ).exists()

        saved_bookmark = bookmarks.create_bookmark(
            bookmark,
            tag_string,
            self.context["user"],
            disable_html_snapshot=disable_html_snapshot,
        )
        # Replace aliases only for newly created bookmarks. Alias changes never
        # trigger snapshots, which remain tied to the main URL.
        if url_aliases and not is_merge:
            self._save_url_aliases(saved_bookmark, url_aliases)
        # Unless scraping is explicitly disabled, enhance bookmark with website
        # metadata to preserve backwards compatibility with clients that expect
        # title and description to be populated automatically when left empty
        if not disable_scraping:
            bookmarks.enhance_with_website_metadata(saved_bookmark)
        return saved_bookmark

    def update(self, instance: Bookmark, validated_data):
        tag_names = validated_data.pop("tag_names", instance.tag_names)
        tag_string = build_tag_string(tag_names)
        url_aliases = validated_data.pop("url_aliases", None)

        for field_name, field in self.fields.items():
            if not field.read_only and field_name in validated_data:
                setattr(instance, field_name, validated_data[field_name])

        updated = bookmarks.update_bookmark(instance, tag_string, self.context["user"])
        # Only replace aliases when the client included the field, so partial
        # updates that omit url_aliases keep the existing aliases
        if url_aliases is not None:
            self._save_url_aliases(updated, url_aliases)
        return updated

    def _save_url_aliases(self, bookmark: Bookmark, alias_data: list[dict]):
        try:
            replace_bookmark_aliases(bookmark, alias_data)
        except DuplicateUrlError as error:
            raise serializers.ValidationError({"url_aliases": str(error)}) from error

    def validate(self, attrs):
        # When creating a bookmark, the service logic prevents duplicate URLs by
        # updating the existing bookmark instead. When editing a bookmark,
        # there is no assumption that it would update a different bookmark if
        # the URL is a duplicate, so raise a validation error in that case.
        if self.instance and "url" in attrs:
            is_duplicate = (
                Bookmark.query_existing(self.instance.owner, attrs["url"])
                .exclude(pk=self.instance.pk)
                .exists()
            )
            if is_duplicate:
                raise serializers.ValidationError(
                    {"url": "A bookmark with this URL already exists."}
                )

        # Validate that submitted aliases do not collide with any main URL or
        # alias of the same owner, and that there are no duplicate alias URLs
        alias_data = attrs.get("url_aliases")
        if alias_data:
            owner = self.instance.owner if self.instance else self.context["user"]
            seen_urls = set()
            if self.instance and "url" not in attrs:
                seen_urls.add(normalize_url(self.instance.url))
            if "url" in attrs:
                seen_urls.add(normalize_url(attrs["url"]))
            for alias in alias_data:
                normalized_alias_url = normalize_url(alias["url"])
                if normalized_alias_url in seen_urls:
                    raise serializers.ValidationError(
                        {
                            "url_aliases": (
                                f"URL '{alias['url']}' is duplicated within the bookmark."
                            )
                        }
                    )
                seen_urls.add(normalized_alias_url)

                existing = (
                    Bookmark.query_existing(owner, alias["url"])
                    .exclude(pk=self.instance.pk if self.instance else None)
                    .first()
                )
                if existing is not None:
                    raise serializers.ValidationError(
                        {
                            "url_aliases": (
                                f"URL '{alias['url']}' already exists for another bookmark."
                            )
                        }
                    )

        return attrs


class BookmarkAssetSerializer(serializers.ModelSerializer):
    class Meta:
        model = BookmarkAsset
        fields = [
            "id",
            "bookmark",
            "date_created",
            "file_size",
            "asset_type",
            "content_type",
            "display_name",
            "status",
        ]


class TagSerializer(serializers.ModelSerializer):
    class Meta:
        model = Tag
        fields = ["id", "name", "date_added"]
        read_only_fields = ["date_added"]

    def create(self, validated_data):
        return get_or_create_tag(validated_data["name"], self.context["user"])


class UserProfileSerializer(serializers.ModelSerializer):
    class Meta:
        model = UserProfile
        fields = [
            "theme",
            "bookmark_date_display",
            "bookmark_link_target",
            "web_archive_integration",
            "tag_search",
            "enable_sharing",
            "enable_public_sharing",
            "enable_favicons",
            "display_url",
            "permanent_notes",
            "search_preferences",
            "version",
        ]

    version = serializers.ReadOnlyField(default=app_version)

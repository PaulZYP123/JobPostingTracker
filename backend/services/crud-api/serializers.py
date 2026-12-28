"""Django REST Framework serializers preserving CRUD API validation, aliases, and output fields."""

from __future__ import annotations

from typing import Any

from rest_framework import serializers

from databases.jobs.repository import normalize_string_list
from databases.normalization import (
    clean_company_display_name,
    clean_location_display,
    clean_url_for_storage,
)
from models import (
    SLUG_RE,
    _validate_career_url,
    _validate_email,
    _validate_timezone,
)


def _apply_field_aliases(data: Any, alias_map: dict[str, tuple[str, ...]]) -> Any:
    """Copy accepted alias keys into their canonical field names when canonical key is absent."""
    if not isinstance(data, dict):
        return data
    copied = dict(data)
    for canonical, aliases in alias_map.items():
        if canonical in copied:
            continue
        for alias in aliases:
            if alias in copied:
                copied[canonical] = copied[alias]
                break
    return copied


class StrictIntegerField(serializers.IntegerField):
    """IntegerField that rejects booleans (Python isinstance(True, int) is True)."""

    def to_internal_value(self, data: Any) -> int:
        if isinstance(data, bool):
            self.fail("invalid")
        return super().to_internal_value(data)


class PreferenceListField(serializers.Field):
    """Accepts a string or sequence of strings and normalizes via normalize_string_list."""

    def to_internal_value(self, data: Any) -> list[str]:
        if isinstance(data, bool) or isinstance(data, (int, float, dict)):
            raise serializers.ValidationError(f"{self.field_name} must be a string or list of strings")
        if isinstance(data, list) and any(not isinstance(item, str) for item in data):
            raise serializers.ValidationError(f"{self.field_name} entries must be strings")
        items = normalize_string_list(data)
        if self.field_name in ("locations", "target_locations"):
            return [c for c in (clean_location_display(x) for x in items) if c]
        return items

    def to_representation(self, value: Any) -> list[str]:
        return normalize_string_list(value)


# --- Users ---


class UserPreferencesSerializer(serializers.Serializer):
    followed_company_ids = serializers.ListField(
        child=serializers.RegexField(SLUG_RE, max_length=120), max_length=500, required=False
    )
    target_titles = PreferenceListField(required=False)
    target_employment_type = PreferenceListField(required=False)
    notification_turned_on = serializers.BooleanField(required=False)
    locations = PreferenceListField(required=False)

    def to_internal_value(self, data: Any) -> dict[str, Any]:
        if isinstance(data, dict) and "last_notified_at" in data:
            raise serializers.ValidationError({"last_notified_at": "Managed by email delivery"})
        return super().to_internal_value(_apply_field_aliases(data, {
            "followed_company_ids": ("company_ids", "followed_companies"),
            "target_titles": ("target_jobs",),
            "locations": ("target_locations",),
        }))


class UserCreateSerializer(UserPreferencesSerializer):
    email = serializers.CharField(max_length=320)
    display_name = serializers.CharField(
        max_length=200, required=False, allow_null=True, allow_blank=True, default=None
    )
    user_id = serializers.CharField(
        max_length=64, required=False, allow_null=True, default=None
    )
    timezone = serializers.CharField(
        max_length=64, required=False, default="America/New_York"
    )
    digest_hour = StrictIntegerField(min_value=0, max_value=23, required=False, default=10)
    new_subscriber_policy = serializers.ChoiceField(
        choices=["only_new", "include_existing"],
        required=False,
        default="only_new",
    )

    def validate_email(self, value: str) -> str:
        try:
            return _validate_email(value)
        except ValueError as exc:
            raise serializers.ValidationError(str(exc)) from exc

    def validate_timezone(self, value: str) -> str:
        try:
            return _validate_timezone(value)
        except ValueError as exc:
            raise serializers.ValidationError(str(exc)) from exc

    def validate_user_id(self, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not SLUG_RE.match(cleaned):
            raise serializers.ValidationError(
                "user_id must be 2-64 chars of lowercase letters, digits, '_' or '-'"
            )
        return cleaned


class UserUpdateSerializer(UserPreferencesSerializer):
    email = serializers.CharField(max_length=320, required=False, allow_null=True)
    display_name = serializers.CharField(
        max_length=200, required=False, allow_null=True, allow_blank=True
    )
    timezone = serializers.CharField(max_length=64, required=False, allow_null=True)
    digest_hour = StrictIntegerField(
        min_value=0, max_value=23, required=False, allow_null=True
    )
    new_subscriber_policy = serializers.ChoiceField(
        choices=["only_new", "include_existing"],
        required=False,
        allow_null=True,
    )
    is_active = serializers.BooleanField(required=False, allow_null=True)

    def validate_email(self, value: str | None) -> str | None:
        if value is None:
            return None
        try:
            return _validate_email(value)
        except ValueError as exc:
            raise serializers.ValidationError(str(exc)) from exc

    def validate_timezone(self, value: str | None) -> str | None:
        if value is None:
            return None
        try:
            return _validate_timezone(value)
        except ValueError as exc:
            raise serializers.ValidationError(str(exc)) from exc


class UserOutSerializer(serializers.Serializer):
    id = serializers.CharField()
    email = serializers.CharField()
    display_name = serializers.CharField(allow_null=True, default=None)
    timezone = serializers.CharField()
    digest_hour = serializers.IntegerField()
    new_subscriber_policy = serializers.CharField()
    is_active = serializers.BooleanField()
    followed_company_ids = serializers.ListField(child=serializers.CharField())
    target_titles = PreferenceListField()
    target_employment_type = PreferenceListField()
    notification_turned_on = serializers.BooleanField()
    locations = PreferenceListField()
    last_notified_at = serializers.IntegerField(allow_null=True, default=None)
    created_at = serializers.IntegerField()
    updated_at = serializers.IntegerField()


# --- Companies ---


class CompanyCreateSerializer(serializers.Serializer):
    human_review_needed = serializers.BooleanField(required=False, default=False)
    company_id = serializers.CharField(
        max_length=120, required=False, allow_null=True, default=None
    )
    name = serializers.CharField(min_length=1, max_length=200)
    career_url = serializers.CharField(min_length=8, max_length=2048)

    def to_internal_value(self, data: Any) -> dict[str, Any]:
        normalized = _apply_field_aliases(
            data,
            {
                "company_id": ("id",),
                "name": ("company_name",),
                "career_url": ("website_url", "website", "url"),
            },
        )
        return super().to_internal_value(normalized)

    def validate_name(self, value: str) -> str:
        cleaned = clean_company_display_name(value)
        if not cleaned:
            raise serializers.ValidationError("Company name cannot be empty")
        return cleaned

    def validate_career_url(self, value: str) -> str:
        try:
            return clean_url_for_storage(_validate_career_url(value))
        except ValueError as exc:
            raise serializers.ValidationError(str(exc)) from exc

    def validate_company_id(self, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip().lower()
        if not SLUG_RE.match(cleaned):
            raise serializers.ValidationError(
                "company_id must be 2-120 chars of lowercase letters, digits, '_' or '-'"
            )
        return cleaned


class CompanyUpdateSerializer(serializers.Serializer):
    human_review_needed = serializers.BooleanField(required=False)
    name = serializers.CharField(
        min_length=1, max_length=200, required=False, allow_null=True
    )
    career_url = serializers.CharField(
        min_length=8, max_length=2048, required=False, allow_null=True
    )
    is_active = serializers.BooleanField(required=False, allow_null=True)

    def to_internal_value(self, data: Any) -> dict[str, Any]:
        normalized = _apply_field_aliases(
            data,
            {
                "name": ("company_name",),
                "career_url": ("website_url", "website", "url"),
            },
        )
        return super().to_internal_value(normalized)

    def validate_name(self, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = clean_company_display_name(value)
        if not cleaned:
            raise serializers.ValidationError("Company name cannot be empty")
        return cleaned

    def validate_career_url(self, value: str | None) -> str | None:
        if value is None:
            return None
        try:
            return clean_url_for_storage(_validate_career_url(value))
        except ValueError as exc:
            raise serializers.ValidationError(str(exc)) from exc


class CompanyCatalogSerializer(serializers.Serializer):
    id = serializers.CharField()
    name = serializers.CharField()
    career_url = serializers.CharField()
    is_active = serializers.BooleanField()


class CompanyOutSerializer(CompanyCatalogSerializer):
    human_review_needed = serializers.BooleanField()
    created_at = serializers.IntegerField()
    updated_at = serializers.IntegerField()


# --- Subscriptions ---


class SubscriptionCreateSerializer(serializers.Serializer):
    user_id = serializers.CharField(min_length=1, max_length=64)
    company_id = serializers.CharField(min_length=1, max_length=120)
    target_jobs = PreferenceListField(required=False, default=list)
    target_locations = PreferenceListField(required=False, default=list)
    include_existing_jobs = serializers.BooleanField(
        required=False, allow_null=True, default=None
    )

    def to_internal_value(self, data: Any) -> dict[str, Any]:
        normalized = _apply_field_aliases(data, {"target_jobs": ("target_job",), "target_locations": ("locations",)})
        return super().to_internal_value(normalized)


class SubscriptionUpdateSerializer(serializers.Serializer):
    target_jobs = PreferenceListField(required=False, allow_null=True)
    target_locations = PreferenceListField(required=False, allow_null=True)
    include_existing_jobs = serializers.BooleanField(required=False, allow_null=True)
    is_active = serializers.BooleanField(required=False, allow_null=True)

    def to_internal_value(self, data: Any) -> dict[str, Any]:
        normalized = _apply_field_aliases(data, {"target_jobs": ("target_job",), "target_locations": ("locations",)})
        return super().to_internal_value(normalized)


class SubscriptionOutSerializer(serializers.Serializer):
    id = serializers.CharField()
    user_id = serializers.CharField()
    company_id = serializers.CharField()
    company_name = serializers.CharField(allow_null=True, default=None)
    career_url = serializers.CharField(allow_null=True, default=None)
    target_jobs = serializers.ListField(child=serializers.CharField(), default=list)
    target_locations = serializers.ListField(child=serializers.CharField(), default=list)
    include_existing_jobs = serializers.BooleanField()
    is_active = serializers.BooleanField()
    subscribed_at = serializers.IntegerField()
    updated_at = serializers.IntegerField()

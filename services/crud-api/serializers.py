"""Django REST Framework serializers preserving CRUD API validation, aliases, and output fields."""

from __future__ import annotations

from typing import Any

from rest_framework import serializers

from databases.jobs.repository import normalize_string_list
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


class TargetJobsField(serializers.Field):
    """Accepts a string or sequence of strings and normalizes via normalize_string_list."""

    def to_internal_value(self, data: Any) -> list[str]:
        if isinstance(data, bool) or isinstance(data, (int, float, dict)):
            raise serializers.ValidationError("target_jobs must be a string or list of strings")
        if isinstance(data, list) and any(not isinstance(item, str) for item in data):
            raise serializers.ValidationError("target_jobs entries must be strings")
        return normalize_string_list(data)

    def to_representation(self, value: Any) -> list[str]:
        return normalize_string_list(value)


# --- Users ---


class UserCreateSerializer(serializers.Serializer):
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


class UserUpdateSerializer(serializers.Serializer):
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
    last_notified_at = serializers.IntegerField(allow_null=True, default=None)
    created_at = serializers.IntegerField()
    updated_at = serializers.IntegerField()


# --- Companies ---


class CompanyCreateSerializer(serializers.Serializer):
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
                "career_url": ("website", "url"),
            },
        )
        return super().to_internal_value(normalized)

    def validate_name(self, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise serializers.ValidationError("Company name cannot be empty")
        return cleaned

    def validate_career_url(self, value: str) -> str:
        try:
            return _validate_career_url(value)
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
                "career_url": ("website", "url"),
            },
        )
        return super().to_internal_value(normalized)

    def validate_name(self, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            raise serializers.ValidationError("Company name cannot be empty")
        return cleaned

    def validate_career_url(self, value: str | None) -> str | None:
        if value is None:
            return None
        try:
            return _validate_career_url(value)
        except ValueError as exc:
            raise serializers.ValidationError(str(exc)) from exc


class CompanyOutSerializer(serializers.Serializer):
    id = serializers.CharField()
    name = serializers.CharField()
    career_url = serializers.CharField()
    is_active = serializers.BooleanField()
    created_at = serializers.IntegerField()
    updated_at = serializers.IntegerField()


# --- Subscriptions ---


class SubscriptionCreateSerializer(serializers.Serializer):
    user_id = serializers.CharField(min_length=1, max_length=64)
    company_id = serializers.CharField(min_length=1, max_length=120)
    target_jobs = TargetJobsField(required=False, default=list)
    include_existing_jobs = serializers.BooleanField(
        required=False, allow_null=True, default=None
    )

    def to_internal_value(self, data: Any) -> dict[str, Any]:
        normalized = _apply_field_aliases(data, {"target_jobs": ("target_job",)})
        return super().to_internal_value(normalized)


class SubscriptionUpdateSerializer(serializers.Serializer):
    target_jobs = TargetJobsField(required=False, allow_null=True)
    include_existing_jobs = serializers.BooleanField(required=False, allow_null=True)
    is_active = serializers.BooleanField(required=False, allow_null=True)

    def to_internal_value(self, data: Any) -> dict[str, Any]:
        normalized = _apply_field_aliases(data, {"target_jobs": ("target_job",)})
        return super().to_internal_value(normalized)


class SubscriptionOutSerializer(serializers.Serializer):
    id = serializers.CharField()
    user_id = serializers.CharField()
    company_id = serializers.CharField()
    company_name = serializers.CharField(allow_null=True, default=None)
    career_url = serializers.CharField(allow_null=True, default=None)
    target_jobs = serializers.ListField(child=serializers.CharField(), default=list)
    include_existing_jobs = serializers.BooleanField()
    is_active = serializers.BooleanField()
    subscribed_at = serializers.IntegerField()
    updated_at = serializers.IntegerField()

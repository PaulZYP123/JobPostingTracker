"""Django authentication backends for browser Google OAuth sign-in."""

from __future__ import annotations

from django.contrib.auth import get_user_model
from django.contrib.auth.backends import ModelBackend
from django.contrib.auth.hashers import make_password

import browser_auth


class GoogleBackend(ModelBackend):
    """Bind a verified Google OAuth account to a Django user and subscriber profile."""

    def authenticate(self, request, *, credential=None, csrf=None, user_repo=None, **kwargs):
        if credential is None or not csrf or user_repo is None:
            return None
        subject, email = browser_auth.google_user(user_repo, credential, csrf)
        model = get_user_model()
        user, created = model.objects.get_or_create(
            username=f"google_{subject}",
            defaults={
                "email": email,
                "password": make_password(None),
            },
        )
        if not created and user.email != email:
            user.email = email
            user.save(update_fields=["email"])
        return user if self.user_can_authenticate(user) else None

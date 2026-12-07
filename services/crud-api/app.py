"""FastAPI CRUD API for managing users, company sources, and subscriptions (V2 Step 4)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Optional

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query, status
from fastapi.responses import Response

from databases.jobs.repository import MySQLConfig
from databases.subscriptions.repository import (
    DuplicateCompanyError,
    DuplicateSubscriptionError,
    SubscriptionRepository,
)
from databases.users.repository import DuplicateUserError, UserRepository
from services.crawler.utils import slugify_company

from models import (
    CompanyCreate,
    CompanyOut,
    CompanyUpdate,
    SubscriptionCreate,
    SubscriptionOut,
    SubscriptionUpdate,
    UserCreate,
    UserOut,
    UserUpdate,
)


REPO_ROOT = Path(__file__).resolve().parents[2]
load_dotenv(REPO_ROOT / ".env")


class PrettyJSONResponse(Response):
    media_type = "application/json"

    def render(self, content: Any) -> bytes:
        return (json.dumps(content, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def create_app(
    *,
    user_config: Optional[MySQLConfig] = None,
    sub_config: Optional[MySQLConfig] = None,
) -> FastAPI:
    user_repo = UserRepository(config=user_config)
    sub_repo = SubscriptionRepository(config=sub_config)

    app = FastAPI(
        title="JobPostingTracker CRUD API (V2 Step 4)",
        version="2.0.0-step4",
        description="Manages users, company sources, and user-to-company subscriptions in MySQL.",
        default_response_class=PrettyJSONResponse,
    )
    app.state.user_repo = user_repo
    app.state.sub_repo = sub_repo

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "service": "crud-api",
            "databases": {
                "users": user_repo.config.database,
                "subscriptions": sub_repo.config.database,
            },
        }

    # --- Users CRUD ---

    @app.post("/users", response_model=UserOut, status_code=status.HTTP_201_CREATED)
    @app.post("/api/v1/users", response_model=UserOut, status_code=status.HTTP_201_CREATED)
    def create_user(payload: UserCreate) -> UserOut:
        try:
            row = user_repo.create_user(
                email=payload.email,
                display_name=payload.display_name,
                user_id=payload.user_id,
                timezone=payload.timezone,
                digest_hour=payload.digest_hour,
                new_subscriber_policy=payload.new_subscriber_policy,
            )
        except DuplicateUserError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        return UserOut(**row)

    @app.get("/users", response_model=list[UserOut])
    @app.get("/api/v1/users", response_model=list[UserOut])
    def list_users(
        active_only: bool = Query(default=False),
        limit: int = Query(default=100, ge=1, le=500),
    ) -> list[UserOut]:
        return [UserOut(**r) for r in user_repo.list_users(active_only=active_only, limit=limit)]

    @app.get("/users/{user_id}", response_model=UserOut)
    @app.get("/api/v1/users/{user_id}", response_model=UserOut)
    def get_user(user_id: str) -> UserOut:
        row = user_repo.get_user(user_id)
        if row is None:
            raise HTTPException(status_code=404, detail=f"User not found: {user_id}")
        return UserOut(**row)

    @app.patch("/users/{user_id}", response_model=UserOut)
    @app.patch("/api/v1/users/{user_id}", response_model=UserOut)
    def update_user(user_id: str, payload: UserUpdate) -> UserOut:
        try:
            row = user_repo.update_user(
                user_id,
                email=payload.email,
                display_name=payload.display_name,
                timezone=payload.timezone,
                digest_hour=payload.digest_hour,
                new_subscriber_policy=payload.new_subscriber_policy,
                is_active=payload.is_active,
            )
        except DuplicateUserError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        if row is None:
            raise HTTPException(status_code=404, detail=f"User not found: {user_id}")
        return UserOut(**row)

    @app.delete("/users/{user_id}")
    @app.delete("/api/v1/users/{user_id}")
    def delete_user(user_id: str) -> dict[str, Any]:
        deleted = user_repo.delete_user(user_id)
        if not deleted:
            raise HTTPException(status_code=404, detail=f"User not found: {user_id}")
        removed_subs = sub_repo.delete_subscriptions_for_user(user_id)
        return {"deleted": True, "user_id": user_id, "removed_subscriptions": removed_subs}

    # --- Company Sources CRUD ---

    @app.post("/companies", response_model=CompanyOut, status_code=status.HTTP_201_CREATED)
    @app.post("/api/v1/companies", response_model=CompanyOut, status_code=status.HTTP_201_CREATED)
    def create_company(payload: CompanyCreate) -> CompanyOut:
        resolved_id = payload.company_id or slugify_company(payload.name, payload.career_url)
        try:
            row = sub_repo.create_company(
                company_id=resolved_id,
                name=payload.name,
                career_url=payload.career_url,
            )
        except DuplicateCompanyError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        return CompanyOut(**row)

    @app.get("/companies", response_model=list[CompanyOut])
    @app.get("/api/v1/companies", response_model=list[CompanyOut])
    def list_companies(active_only: bool = Query(default=False)) -> list[CompanyOut]:
        return [CompanyOut(**r) for r in sub_repo.list_companies(active_only=active_only)]

    @app.get("/companies/{company_id}", response_model=CompanyOut)
    @app.get("/api/v1/companies/{company_id}", response_model=CompanyOut)
    def get_company(company_id: str) -> CompanyOut:
        row = sub_repo.get_company(company_id)
        if row is None:
            raise HTTPException(status_code=404, detail=f"Company not found: {company_id}")
        return CompanyOut(**row)

    @app.patch("/companies/{company_id}", response_model=CompanyOut)
    @app.patch("/api/v1/companies/{company_id}", response_model=CompanyOut)
    def update_company(company_id: str, payload: CompanyUpdate) -> CompanyOut:
        row = sub_repo.update_company(
            company_id,
            name=payload.name,
            career_url=payload.career_url,
            is_active=payload.is_active,
        )
        if row is None:
            raise HTTPException(status_code=404, detail=f"Company not found: {company_id}")
        return CompanyOut(**row)

    @app.delete("/companies/{company_id}")
    @app.delete("/api/v1/companies/{company_id}")
    def delete_company(company_id: str) -> dict[str, Any]:
        deleted = sub_repo.delete_company(company_id)
        if not deleted:
            raise HTTPException(status_code=404, detail=f"Company not found: {company_id}")
        return {"deleted": True, "company_id": company_id}

    # --- Subscriptions CRUD ---

    @app.post("/subscriptions", response_model=SubscriptionOut, status_code=status.HTTP_201_CREATED)
    @app.post(
        "/api/v1/subscriptions", response_model=SubscriptionOut, status_code=status.HTTP_201_CREATED
    )
    def create_subscription(payload: SubscriptionCreate) -> SubscriptionOut:
        # Validate both referenced entities exist before creating the relationship
        user = user_repo.get_user(payload.user_id)
        if user is None:
            raise HTTPException(
                status_code=404,
                detail=f"Referenced user does not exist: {payload.user_id}",
            )
        company = sub_repo.get_company(payload.company_id)
        if company is None:
            raise HTTPException(
                status_code=404,
                detail=f"Referenced company does not exist: {payload.company_id}",
            )

        include_existing = (
            payload.include_existing_jobs
            if payload.include_existing_jobs is not None
            else (user["new_subscriber_policy"] == "include_existing")
        )
        try:
            row = sub_repo.create_subscription(
                user_id=user["id"],
                company_id=company["id"],
                target_jobs=payload.target_jobs,
                include_existing_jobs=include_existing,
            )
        except DuplicateSubscriptionError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        return SubscriptionOut(**row)

    @app.get("/subscriptions", response_model=list[SubscriptionOut])
    @app.get("/api/v1/subscriptions", response_model=list[SubscriptionOut])
    def list_subscriptions(
        user_id: Optional[str] = Query(default=None),
        company_id: Optional[str] = Query(default=None),
        active_only: bool = Query(default=False),
        limit: int = Query(default=100, ge=1, le=500),
    ) -> list[SubscriptionOut]:
        rows = sub_repo.list_subscriptions(
            user_id=user_id,
            company_id=company_id,
            active_only=active_only,
            limit=limit,
        )
        return [SubscriptionOut(**r) for r in rows]

    @app.get("/subscriptions/{subscription_id}", response_model=SubscriptionOut)
    @app.get("/api/v1/subscriptions/{subscription_id}", response_model=SubscriptionOut)
    def get_subscription(subscription_id: str) -> SubscriptionOut:
        row = sub_repo.get_subscription(subscription_id)
        if row is None:
            raise HTTPException(status_code=404, detail=f"Subscription not found: {subscription_id}")
        return SubscriptionOut(**row)

    @app.patch("/subscriptions/{subscription_id}", response_model=SubscriptionOut)
    @app.patch("/api/v1/subscriptions/{subscription_id}", response_model=SubscriptionOut)
    def update_subscription(subscription_id: str, payload: SubscriptionUpdate) -> SubscriptionOut:
        row = sub_repo.update_subscription(
            subscription_id,
            target_jobs=payload.target_jobs,
            include_existing_jobs=payload.include_existing_jobs,
            is_active=payload.is_active,
        )
        if row is None:
            raise HTTPException(status_code=404, detail=f"Subscription not found: {subscription_id}")
        return SubscriptionOut(**row)

    @app.delete("/subscriptions/{subscription_id}")
    @app.delete("/api/v1/subscriptions/{subscription_id}")
    def delete_subscription(subscription_id: str) -> dict[str, Any]:
        deleted = sub_repo.delete_subscription(subscription_id)
        if not deleted:
            raise HTTPException(status_code=404, detail=f"Subscription not found: {subscription_id}")
        return {"deleted": True, "subscription_id": subscription_id}

    @app.get("/crawl-plan")
    @app.get("/api/v1/crawl-plan")
    def crawl_plan() -> list[dict[str, Any]]:
        return sub_repo.list_companies_to_crawl()

    return app


app = create_app()

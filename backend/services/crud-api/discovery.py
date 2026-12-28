"""Company Discovery workflow coordinating Agent A, Agent B, and Career Site CRUD."""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Optional, Protocol

import httpx

from databases.normalization import clean_company_display_name, clean_url_for_storage
from databases.subscriptions.repository import DuplicateCompanyError, SubscriptionRepository
from databases.users.repository import UserRepository
from discovery_queue import Operations
from models import _validate_career_url
from services.agent.models import (
    ExistingSiteCheckRequest,
    ProposalRequest,
    VerificationRequest,
)
from services.agent.service import AgentError, AgentService
from services.crawler.utils import slugify_company


DISCOVERY_TASK_TTL_SECONDS = 3600
DISCOVERY_REDIS_KEY_PREFIX = "jobalerts:discovery:task:"


class DiscoveryAgentClient(Protocol):
    def propose(self, company_name: str) -> Optional[str]: ...
    def verify(self, company_name: str, candidate_url: str) -> tuple[bool, Optional[str]]: ...


class HTTPAgentClient:
    """Calls the internal FastAPI Agent Service over HTTP."""

    def __init__(self, base_url: str, *, timeout: float = 20.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def propose(self, company_name: str) -> Optional[str]:
        try:
            with httpx.Client(timeout=self.timeout) as client:
                res = client.post(
                    f"{self.base_url}/agents/propose",
                    json={"company_name": company_name},
                )
        except Exception as exc:
            raise AgentError(502, "provider_error", "Agent proposal service unavailable.") from exc
        if not res.is_success:
            msg = (res.json().get("error") or {}).get("message") if res.headers.get("content-type", "").startswith("application/json") else None
            raise AgentError(res.status_code, "provider_error", msg or "Could not propose a careers URL.")
        return res.json().get("career_url")

    def verify(self, company_name: str, candidate_url: str) -> tuple[bool, Optional[str]]:
        try:
            with httpx.Client(timeout=self.timeout) as client:
                res = client.post(
                    f"{self.base_url}/agents/verify",
                    json={"company_name": company_name, "candidate_url": candidate_url},
                )
        except Exception as exc:
            raise AgentError(502, "provider_error", "Agent verification service unavailable.") from exc
        if not res.is_success:
            msg = (res.json().get("error") or {}).get("message") if res.headers.get("content-type", "").startswith("application/json") else None
            raise AgentError(res.status_code, "provider_error", msg or "Could not verify the careers URL.")
        data = res.json()
        return bool(data.get("verified")), data.get("hint")


class LocalAgentClient:
    """In-process wrapper around AgentService when AGENT_SERVICE_URL is not configured."""

    def __init__(self, service: Optional[AgentService] = None) -> None:
        self._service = service

    def _get_service(self) -> AgentService:
        if self._service is None:
            self._service = AgentService()
        return self._service

    def propose(self, company_name: str) -> Optional[str]:
        proposal = self._get_service().propose(ProposalRequest(company_name=company_name))
        return proposal.career_url

    def verify(self, company_name: str, candidate_url: str) -> tuple[bool, Optional[str]]:
        res = self._get_service().verify(
            VerificationRequest(company_name=company_name, candidate_url=candidate_url)
        )
        return res.verified, res.hint


class DiscoveryTaskStore:
    """Stores short-lived discovery workflow state in Redis when available, or memory."""

    def __init__(self, redis_client: Any = None) -> None:
        self._redis = redis_client
        self._lock = threading.Lock()
        self._tasks: dict[str, dict[str, Any]] = {}

    def save(self, task: dict[str, Any]) -> None:
        task_id = task["id"]
        if self._redis is not None:
            try:
                self._redis.set(
                    f"{DISCOVERY_REDIS_KEY_PREFIX}{task_id}",
                    json.dumps(task, ensure_ascii=False),
                    ex=DISCOVERY_TASK_TTL_SECONDS,
                )
                return
            except Exception:
                pass
        with self._lock:
            self._tasks[task_id] = dict(task)

    def get(self, task_id: str) -> Optional[dict[str, Any]]:
        if self._redis is not None:
            try:
                raw = self._redis.get(f"{DISCOVERY_REDIS_KEY_PREFIX}{task_id}")
                if raw is not None:
                    return json.loads(raw)
            except Exception:
                pass
        with self._lock:
            row = self._tasks.get(task_id)
            return dict(row) if row is not None else None


class DiscoveryWorkflow:
    """Executes manual and automatic company discovery with user confirmation."""

    def __init__(
        self,
        *,
        user_repo: UserRepository,
        sub_repo: SubscriptionRepository,
        agent_client: Optional[DiscoveryAgentClient] = None,
        redis_client: Any = None,
        max_workers: int = 4,
        operations: Optional[Operations] = None,
    ) -> None:
        self.user_repo = user_repo
        self.sub_repo = sub_repo
        if agent_client is not None:
            self.agent_client: DiscoveryAgentClient = agent_client
        else:
            agent_url = os.getenv("AGENT_SERVICE_URL", "").strip()
            self.agent_client = HTTPAgentClient(agent_url) if agent_url else LocalAgentClient()
        if operations is None and os.getenv("DISCOVERY_QUEUE"):
            operations = Operations(sub_repo.config)
        self.store = operations or DiscoveryTaskStore(redis_client=redis_client)
        self._executor = ThreadPoolExecutor(
            max_workers=max(1, max_workers), thread_name_prefix="jobalerts-discovery"
        )

    def submit_task(
        self,
        *,
        user_id: str,
        name: Any,
        url: Any = None,
        operation_key: Optional[str] = None,
    ) -> tuple[int, dict[str, Any]]:
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 200:
            return 422, {"detail": "Provide a non-empty company name up to 200 characters."}
        clean_name = clean_company_display_name(name)
        clean_url: Optional[str] = None
        if url is not None and str(url).strip() != "":
            if not isinstance(url, str):
                return 422, {"detail": "url must be a valid HTTP or HTTPS careers URL."}
            try:
                clean_url = clean_url_for_storage(_validate_career_url(url))
            except ValueError as exc:
                return 422, {"detail": str(exc)}

        task_id = f"disc_{uuid.uuid4().hex[:16]}"
        if operation_key and isinstance(self.store, Operations):
            scope = json.dumps([user_id, operation_key]).encode()
            task_id = "disc_" + hashlib.sha256(scope).hexdigest()[:32]
        now = int(time.time())
        task: dict[str, Any] = {
            "id": task_id,
            "user_id": user_id,
            "name": clean_name,
            "url": clean_url,
            "status": "Queued",
            "review": None,
            "error": None,
            "company": None,
            "created_at": now,
            "updated_at": now,
        }
        if isinstance(self.store, Operations):
            if not self.store.create(task):
                return 409, {"detail": "Discovery key already used for different input"}
        else:
            self.store.save(task)
            self._executor.submit(self._run_task, task_id)
        payload: dict[str, Any] = {
            "id": task_id,
            "name": clean_name,
            "status": "Queued",
        }
        if clean_url:
            payload["url"] = clean_url
        return 202, payload

    def _run_task(self, task_id: str) -> None:
        task = self.store.get(task_id)
        if task is None:
            return
        task["status"] = "Processing"
        task["updated_at"] = int(time.time())
        self.store.save(task)

        try:
            candidate_url = task.get("url")
            if not candidate_url:
                proposed = self.agent_client.propose(task["name"])
                if not proposed:
                    task["status"] = "Failed"
                    task["error"] = (
                        "Could not find an official careers page for this company. "
                        "Try Manual Entry with the careers URL."
                    )
                    task["updated_at"] = int(time.time())
                    self.store.save(task)
                    return
                candidate_url = clean_url_for_storage(_validate_career_url(proposed))

            verified, hint = self.agent_client.verify(task["name"], candidate_url)
            if not verified:
                task["status"] = "Failed"
                task["error"] = (
                    hint or "Check the company name and try its official job listings URL."
                )
                task["updated_at"] = int(time.time())
                self.store.save(task)
                return

            check = AgentService.check_existing_site(
                self.sub_repo,
                ExistingSiteCheckRequest(
                    company_name=task["name"],
                    candidate_url=candidate_url,
                ),
            )
            if check.exists and check.company is not None:
                review = {
                    "name": check.company["name"],
                    "url": check.company["career_url"],
                    "location": None,
                    "existing_id": check.company["id"],
                }
            else:
                review = {
                    "name": task["name"],
                    "url": candidate_url,
                    "location": None,
                    "existing_id": None,
                }
            task["status"] = "Awaiting confirmation"
            task["review"] = review
            task["error"] = None
            task["updated_at"] = int(time.time())
            self.store.save(task)
        except AgentError as exc:
            task["status"] = "Failed"
            task["error"] = str(exc)
            task["updated_at"] = int(time.time())
            self.store.save(task)
        except Exception:
            task["status"] = "Failed"
            task["error"] = "Company verification failed. Please retry or use Manual Entry."
            task["updated_at"] = int(time.time())
            self.store.save(task)

    def get_task_response(
        self, task_id: str, *, actor_uid: str, is_staff: bool
    ) -> tuple[int, dict[str, Any]]:
        task = self.store.get(task_id)
        if task is None:
            return 404, {"detail": f"Discovery task not found: {task_id}"}
        if not is_staff and task["user_id"] != actor_uid:
            return 403, {"detail": "Subscribers may only access their own discovery tasks"}
        return 200, {
            "id": task["id"],
            "name": task["name"],
            "url": task.get("url"),
            "status": task["status"],
            "review": task.get("review"),
            "error": task.get("error"),
            "company": task.get("company"),
        }

    def confirm_task(
        self, task_id: str, *, actor_uid: str, is_staff: bool
    ) -> tuple[int, dict[str, Any]]:
        task = self.store.get(task_id)
        if task is None:
            return 404, {"detail": f"Discovery task not found: {task_id}"}
        if not is_staff and task["user_id"] != actor_uid:
            return 403, {"detail": "Subscribers may only confirm their own discovery tasks"}
        if task["status"] == "Completed" and task.get("company"):
            return 200, task["company"]
        if task["status"] != "Awaiting confirmation" or not task.get("review"):
            return 409, {"detail": "Discovery task is not awaiting confirmation"}

        review = task["review"]
        company = None
        existing_id = review.get("existing_id")
        if existing_id:
            company = self.sub_repo.get_company(existing_id)
        if company is None:
            company = self.sub_repo.find_existing_company(
                name=review["name"],
                career_url=review["url"],
                active_only=False,
            )
        if company is not None:
            if not company["is_active"]:
                company = self.sub_repo.update_company(company["id"], is_active=True) or company
        else:
            resolved_id = slugify_company(review["name"], review["url"])
            try:
                company = self.sub_repo.create_company(
                    company_id=resolved_id,
                    name=review["name"],
                    career_url=review["url"],
                    human_review_needed=False,
                )
            except DuplicateCompanyError:
                company = self.sub_repo.find_existing_company(
                    name=review["name"],
                    career_url=review["url"],
                    active_only=False,
                ) or self.sub_repo.get_company(resolved_id)
                if company is None:
                    return 409, {"detail": "Company already exists; please retry search."}

        subscriber_uid = task["user_id"] if is_staff else actor_uid
        user_row = self.user_repo.get_user(subscriber_uid)
        include_existing = (
            user_row is not None and user_row["new_subscriber_policy"] == "include_existing"
        )
        self.sub_repo.follow_companies(
            subscriber_uid,
            [company["id"]],
            include_existing_jobs=include_existing,
        )
        catalog_company = {
            "id": company["id"],
            "name": company["name"],
            "career_url": company["career_url"],
            "is_active": bool(company["is_active"]),
        }
        task["status"] = "Completed"
        task["company"] = catalog_company
        task["updated_at"] = int(time.time())
        self.store.save(task)
        return 200, catalog_company

    def close(self) -> None:
        self._executor.shutdown(wait=False, cancel_futures=True)

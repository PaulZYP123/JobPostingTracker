import { provideHttpClient } from "@angular/common/http";
import {
  HttpTestingController,
  provideHttpClientTesting,
} from "@angular/common/http/testing";
import { TestBed } from "@angular/core/testing";
import { firstValueFrom } from "rxjs";

import { ApiClientService, API_BASE_URL } from "./api-client.service";
import {
  LinkConfirmationRequiredError,
  SessionExpiredError,
} from "./models";

describe("ApiClientService", () => {
  let service: ApiClientService;
  let httpMock: HttpTestingController;

  beforeEach(() => {
    TestBed.configureTestingModule({
      providers: [
        provideHttpClient(),
        provideHttpClientTesting(),
        { provide: API_BASE_URL, useValue: "/api/v1" },
        ApiClientService,
      ],
    });
    service = TestBed.inject(ApiClientService);
    httpMock = TestBed.inject(HttpTestingController);
  });

  afterEach(() => {
    httpMock.verify();
  });

  it("enforces same-origin API URLs and rejects cross-origin targets", async () => {
    TestBed.resetTestingModule();
    TestBed.configureTestingModule({
      providers: [
        provideHttpClient(),
        provideHttpClientTesting(),
        { provide: API_BASE_URL, useValue: "https://evil.example.invalid/api/v1" },
        ApiClientService,
      ],
    });
    const badService = TestBed.inject(ApiClientService);
    await expectAsync(
      firstValueFrom(badService.getCompanies()),
    ).toBeRejectedWithError(/Same-origin API required/);
  });

  it("attaches CSRF token and reuses the same X-Idempotency-Key across retryable failures", async () => {
    const subPromise = firstValueFrom(
      service.createSubscription("usr_1", "stripe"),
    );

    const csrfReq = httpMock.expectOne("/api/v1/auth/csrf");
    expect(csrfReq.request.method).toBe("GET");
    expect(csrfReq.request.withCredentials).toBeTrue();
    csrfReq.flush({ csrf_token: "csrf-abc", nonce: "nonce-1" });

    const attempt1 = httpMock.expectOne("/api/v1/subscriptions");
    expect(attempt1.request.method).toBe("POST");
    expect(attempt1.request.headers.get("X-CSRFToken")).toBe("csrf-abc");
    const firstKey = attempt1.request.headers.get("X-Idempotency-Key");
    expect(firstKey).toBeTruthy();
    attempt1.flush(
      { detail: "Redis unavailable", error_code: "stream_broker_unavailable", retryable: true },
      { status: 503, statusText: "Service Unavailable", headers: { "Retry-After": "0" } },
    );

    await new Promise((r) => setTimeout(r, 20));

    const attempt2 = httpMock.expectOne("/api/v1/subscriptions");
    expect(attempt2.request.headers.get("X-Idempotency-Key")).toBe(firstKey);
    expect(attempt2.request.headers.get("X-CSRFToken")).toBe("csrf-abc");
    attempt2.flush(
      { detail: "In progress", error_code: "idempotency_in_progress", retryable: true },
      { status: 409, statusText: "Conflict", headers: { "Retry-After": "0" } },
    );

    await new Promise((r) => setTimeout(r, 20));

    const attempt3 = httpMock.expectOne("/api/v1/subscriptions");
    expect(attempt3.request.headers.get("X-Idempotency-Key")).toBe(firstKey);
    attempt3.flush({
      id: "sub_1",
      user_id: "usr_1",
      company_id: "stripe",
      company_name: "Stripe",
      career_url: "https://stripe.com/jobs",
      is_active: true,
    });

    const created = await subPromise;
    expect(created.id).toBe("sub_1");
    expect(created.company_id).toBe("stripe");
  });

  it("handles 409 account_link_confirmation_required and explicit owner confirmation", async () => {
    const challengePromise = firstValueFrom(service.getAuthChallenge());
    httpMock
      .expectOne("/api/v1/auth/csrf")
      .flush({ csrf_token: "csrf-login", nonce: "nonce-xyz" });
    const challenge = await challengePromise;
    expect(challenge).toEqual({ csrfToken: "csrf-login", nonce: "nonce-xyz" });

    const loginPromise = firstValueFrom(
      service.signInWithGoogle("google-id-token", challenge.csrfToken),
    );
    const postReq = httpMock.expectOne("/api/v1/auth/session");
    expect(postReq.request.method).toBe("POST");
    expect(postReq.request.headers.get("X-CSRFToken")).toBe("csrf-login");
    expect(postReq.request.body).toEqual({ credential: "google-id-token" });
    postReq.flush(
      {
        authenticated: false,
        link_confirmation_required: true,
        error_code: "account_link_confirmation_required",
        detail: "Existing account found.",
        email: "legacy@example.org",
        link_token: "link-tok-123",
        csrf_token: "csrf-confirm-2",
      },
      { status: 409, statusText: "Conflict" },
    );

    let caught: unknown;
    try {
      await loginPromise;
    } catch (err) {
      caught = err;
    }
    expect(caught instanceof LinkConfirmationRequiredError).toBeTrue();
    const linkErr = caught as LinkConfirmationRequiredError;
    expect(linkErr.challenge.email).toBe("legacy@example.org");
    expect(linkErr.challenge.linkToken).toBe("link-tok-123");

    const confirmPromise = firstValueFrom(
      service.confirmAccountLink(linkErr.challenge.linkToken, linkErr.challenge.csrfToken),
    );
    const confirmReq = httpMock.expectOne("/api/v1/auth/session");
    expect(confirmReq.request.method).toBe("POST");
    expect(confirmReq.request.headers.get("X-CSRFToken")).toBe("csrf-confirm-2");
    expect(confirmReq.request.body).toEqual({
      confirm_link: true,
      link_token: "link-tok-123",
    });
    confirmReq.flush({
      authenticated: true,
      user_id: "usr_legacy",
      email: "legacy@example.org",
      is_staff: false,
      auth_method: "django_session",
      csrf_token: "csrf-authed",
      linked_existing_account: true,
    });
    const linked = await confirmPromise;
    expect(linked.authenticated).toBeTrue();
    expect(linked.user_id).toBe("usr_legacy");
  });

  it("raises SessionExpiredError on 401 and sends CSRF header on logout", async () => {
    const subsPromise = firstValueFrom(service.getSubscriptions("usr_1"));
    httpMock
      .expectOne("/api/v1/subscriptions?active_only=true&limit=500&user_id=usr_1")
      .flush({ detail: "Authentication required" }, { status: 401, statusText: "Unauthorized" });

    await expectAsync(subsPromise).toBeRejectedWithError(SessionExpiredError);

    const logoutPromise = firstValueFrom(service.logout());
    httpMock.expectOne("/api/v1/auth/csrf").flush({ csrf_token: "csrf-del", nonce: "n" });
    const delReq = httpMock.expectOne("/api/v1/auth/session");
    expect(delReq.request.method).toBe("DELETE");
    expect(delReq.request.headers.get("X-CSRFToken")).toBe("csrf-del");
    delReq.flush({ authenticated: false, logged_out: true });
    await logoutPromise;
  });

  it("updates V6 user preferences via protected PATCH with CSRF and idempotency key", async () => {
    const patchPromise = firstValueFrom(
      service.updateUserProfile("usr_1", {
        target_titles: ["Backend Engineer"],
        locations: ["Remote"],
        target_employment_type: ["Full-time", "Co-op"],
        notification_turned_on: false,
      }),
    );

    httpMock.expectOne("/api/v1/auth/csrf").flush({ csrf_token: "csrf-pref", nonce: "n" });
    const patchReq = httpMock.expectOne("/api/v1/users/usr_1");
    expect(patchReq.request.method).toBe("PATCH");
    expect(patchReq.request.headers.get("X-CSRFToken")).toBe("csrf-pref");
    expect(patchReq.request.headers.get("X-Idempotency-Key")).toBeTruthy();
    expect(patchReq.request.body).toEqual({
      target_titles: ["Backend Engineer"],
      locations: ["Remote"],
      target_employment_type: ["Full-time", "Co-op"],
      notification_turned_on: false,
    });
    patchReq.flush({
      id: "usr_1",
      email: "alice@example.org",
      display_name: "Alice",
      timezone: "America/New_York",
      digest_hour: 10,
      new_subscriber_policy: "only_new",
      is_active: true,
      followed_company_ids: ["stripe"],
      target_titles: ["Backend Engineer"],
      locations: ["Remote"],
      target_employment_type: ["Full-time", "Co-op"],
      notification_turned_on: false,
      last_notified_at: null,
    });

    const updated = await patchPromise;
    expect(updated.notification_turned_on).toBeFalse();
    expect(updated.target_employment_type).toEqual(["Full-time", "Co-op"]);
  });
});

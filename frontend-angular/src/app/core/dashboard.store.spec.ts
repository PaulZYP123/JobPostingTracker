import { provideHttpClient } from "@angular/common/http";
import {
  HttpTestingController,
  provideHttpClientTesting,
} from "@angular/common/http/testing";
import { TestBed } from "@angular/core/testing";
import { firstValueFrom } from "rxjs";

import { ApiClientService, API_BASE_URL } from "./api-client.service";
import { DashboardStore } from "./dashboard.store";

describe("DashboardStore (Returning-User Parallel Loading - V5 Issue 7 Fix)", () => {
  let store: DashboardStore;
  let httpMock: HttpTestingController;

  const catalog = [
    { id: "stripe", name: "Stripe", career_url: "https://stripe.com/jobs", is_active: true },
    { id: "shopify", name: "Shopify", career_url: "https://www.shopify.com/careers", is_active: true },
    { id: "bad", name: "Bad", career_url: "javascript:alert(1)", is_active: true },
  ];

  const userSubs = [
    {
      id: "sub_stripe",
      user_id: "usr_alice",
      company_id: "stripe",
      company_name: "Stripe",
      career_url: "https://stripe.com/jobs",
      is_active: true,
    },
  ];

  beforeEach(() => {
    TestBed.configureTestingModule({
      providers: [
        provideHttpClient(),
        provideHttpClientTesting(),
        { provide: API_BASE_URL, useValue: "/api/v1" },
        ApiClientService,
        DashboardStore,
      ],
    });
    store = TestBed.inject(DashboardStore);
    httpMock = TestBed.inject(HttpTestingController);
  });

  afterEach(() => {
    httpMock.verify();
  });

  it("starts ONE session lookup alongside catalog, shows user immediately, and filters when catalog resolves BEFORE subscriptions", async () => {
    const boot = store.bootstrap();

    // Exactly one /auth/session and one /companies started in parallel; zero /subscriptions yet!
    const sessionReq = httpMock.expectOne("/api/v1/auth/session");
    const companiesReq = httpMock.expectOne("/api/v1/companies?active_only=true");
    httpMock.expectNone((req) => req.url.includes("/subscriptions"));

    // Concurrent guard check reuses the in-flight session lookup instead of issuing a second call!
    const guardCheck = firstValueFrom(store.ensureSession());
    httpMock.expectNone((req) => req.url.includes("/auth/session"));

    // 1) Catalog arrives FIRST (fast catalog)
    companiesReq.flush(catalog);
    expect(store.user()).toBeNull();

    // 2) Session resolves -> user info appears IMMEDIATELY, and subscriptions request starts NOW
    sessionReq.flush({
      authenticated: true,
      user_id: "usr_alice",
      email: "alice@example.org",
      is_staff: false,
      auth_method: "django_session",
    });

    const guardUser = await guardCheck;
    expect(guardUser?.id).toBe("usr_alice");
    expect(store.user()?.email).toBe("alice@example.org");
    expect(store.sessionReady()).toBeTrue();

    // While subscriptions are still loading, discover list must NOT prematurely show subscribed companies
    expect(store.listsLoading()).toBeTrue();
    const subsReq = httpMock.expectOne(
      "/api/v1/subscriptions?active_only=true&limit=500&user_id=usr_alice",
    );

    // 3) Subscriptions resolve -> both lists ready, Stripe is filtered out of Discover!
    subsReq.flush(userSubs);
    await boot;

    expect(store.listsLoading()).toBeFalse();
    expect(store.subscriptions().map((c) => c.id)).toEqual(["stripe"]);
    expect(store.discoverCompanies().map((c) => c.id)).toEqual(["shopify"]);
  });

  it("filters cleanly when subscriptions resolve BEFORE the company catalog", async () => {
    const boot = store.bootstrap();

    const sessionReq = httpMock.expectOne("/api/v1/auth/session");
    const companiesReq = httpMock.expectOne("/api/v1/companies?active_only=true");

    // 1) Session resolves first -> user visible immediately, subscriptions triggered
    sessionReq.flush({
      authenticated: true,
      user_id: "usr_alice",
      email: "alice@example.org",
      is_staff: false,
      auth_method: "django_session",
    });
    expect(store.user()?.id).toBe("usr_alice");

    // 2) Subscriptions arrive BEFORE catalog finishes
    const subsReq = httpMock.expectOne(
      "/api/v1/subscriptions?active_only=true&limit=500&user_id=usr_alice",
    );
    subsReq.flush(userSubs);
    expect(store.subscriptions().map((c) => c.id)).toEqual(["stripe"]);
    expect(store.listsLoading()).toBeTrue();

    // 3) Catalog arrives last -> Stripe is filtered out immediately
    companiesReq.flush(catalog);
    await boot;

    expect(store.listsLoading()).toBeFalse();
    expect(store.discoverCompanies().map((c) => c.id)).toEqual(["shopify"]);
  });

  it("skips subscriptions completely on signed-out visits and shows the public catalog", async () => {
    const boot = store.bootstrap();

    const sessionReq = httpMock.expectOne("/api/v1/auth/session");
    const companiesReq = httpMock.expectOne("/api/v1/companies?active_only=true");

    sessionReq.flush({
      authenticated: false,
      user_id: null,
      email: null,
      is_staff: false,
      auth_method: "anonymous",
    });
    companiesReq.flush(catalog);
    await boot;

    httpMock.expectNone((req) => req.url.includes("/subscriptions"));
    expect(store.user()).toBeNull();
    expect(store.subscriptions()).toEqual([]);
    expect(store.discoverCompanies().map((c) => c.id)).toEqual(["stripe", "shopify"]);
  });

  it("surfaces a recoverable error instead of an empty list when subscriptions fail", async () => {
    const boot = store.bootstrap();

    const sessionReq = httpMock.expectOne("/api/v1/auth/session");
    const companiesReq = httpMock.expectOne("/api/v1/companies?active_only=true");

    sessionReq.flush({
      authenticated: true,
      user_id: "usr_alice",
      email: "alice@example.org",
      is_staff: false,
      auth_method: "django_session",
    });
    companiesReq.flush(catalog);

    httpMock
      .expectOne("/api/v1/subscriptions?active_only=true&limit=500&user_id=usr_alice")
      .flush({ detail: "Stream timeout" }, { status: 504, statusText: "Gateway Timeout" });

    await boot;
    expect(store.error()).toContain("Stream timeout");
    expect(store.listsLoading()).toBeFalse();
  });
});

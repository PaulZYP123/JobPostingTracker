import { provideHttpClient } from "@angular/common/http";
import {
  HttpTestingController,
  provideHttpClientTesting,
} from "@angular/common/http/testing";
import { TestBed } from "@angular/core/testing";
import { provideNoopAnimations } from "@angular/platform-browser/animations";
import { provideRouter, Router } from "@angular/router";

import { appRoutes } from "./app.routes";
import { ApiClientService, API_BASE_URL } from "./core/api-client.service";
import { DashboardStore } from "./core/dashboard.store";

describe("Deep-link Routing & Shared Session Guard", () => {
  let router: Router;
  let httpMock: HttpTestingController;
  let store: DashboardStore;

  beforeEach(() => {
    TestBed.configureTestingModule({
      providers: [
        provideNoopAnimations(),
        provideRouter(appRoutes),
        provideHttpClient(),
        provideHttpClientTesting(),
        { provide: API_BASE_URL, useValue: "/api/v1" },
        ApiClientService,
        DashboardStore,
      ],
    });
    router = TestBed.inject(Router);
    httpMock = TestBed.inject(HttpTestingController);
    store = TestBed.inject(DashboardStore);
  });

  afterEach(() => {
    httpMock.verify();
  });

  it("allows signed-out deep links to /discover and /unsubscribe without a session", async () => {
    const okDiscover = await router.navigateByUrl("/discover");
    expect(okDiscover).toBeTrue();
    expect(router.url).toBe("/discover");

    const okUnsub = await router.navigateByUrl("/unsubscribe?token=signed-abc");
    expect(okUnsub).toBeTrue();
    expect(router.url).toContain("/unsubscribe");
  });

  it("guards /preferences using the shared single session lookup and redirects signed-out visitors", async () => {
    const boot = store.bootstrap();
    const navPromise = router.navigateByUrl("/preferences");

    // Only ONE /auth/session call despite both bootstrap() and authGuard running!
    const sessionReq = httpMock.expectOne("/api/v1/auth/session");
    const companiesReq = httpMock.expectOne("/api/v1/companies?active_only=true");

    sessionReq.flush({
      authenticated: false,
      user_id: null,
      email: null,
      is_staff: false,
      auth_method: "anonymous",
    });
    companiesReq.flush([]);

    await Promise.all([boot, navPromise]);
    expect(router.url).toBe("/");
    expect(store.signInPrompted()).toBeTrue();
  });

  it("allows authenticated deep link directly to /preferences using the shared session lookup", async () => {
    const boot = store.bootstrap();
    const navPromise = router.navigateByUrl("/preferences");

    const sessionReq = httpMock.expectOne("/api/v1/auth/session");
    const companiesReq = httpMock.expectOne("/api/v1/companies?active_only=true");

    sessionReq.flush({
      authenticated: true,
      user_id: "usr_1",
      email: "alice@example.org",
      is_staff: false,
      auth_method: "django_session",
    });
    companiesReq.flush([]);
    httpMock
      .expectOne("/api/v1/subscriptions?active_only=true&limit=500&user_id=usr_1")
      .flush([]);

    await Promise.all([boot, navPromise]);
    expect(router.url).toBe("/preferences");
  });
});

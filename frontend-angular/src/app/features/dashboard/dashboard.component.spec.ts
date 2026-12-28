import { provideHttpClient } from "@angular/common/http";
import {
  HttpTestingController,
  provideHttpClientTesting,
} from "@angular/common/http/testing";
import { fakeAsync, TestBed, tick } from "@angular/core/testing";
import { provideNoopAnimations } from "@angular/platform-browser/animations";
import { provideRouter } from "@angular/router";

import { ApiClientService, API_BASE_URL } from "../../core/api-client.service";
import { DashboardStore } from "../../core/dashboard.store";
import { DashboardComponent } from "./dashboard.component";

describe("DashboardComponent (200 ms RxJS Search, Stale Cancellation, Subscriptions CRUD)", () => {
  let httpMock: HttpTestingController;
  let store: DashboardStore;

  beforeEach(async () => {
    await TestBed.configureTestingModule({
      imports: [DashboardComponent],
      providers: [
        provideNoopAnimations(),
        provideRouter([]),
        provideHttpClient(),
        provideHttpClientTesting(),
        { provide: API_BASE_URL, useValue: "/api/v1" },
        ApiClientService,
        DashboardStore,
      ],
    }).compileComponents();

    httpMock = TestBed.inject(HttpTestingController);
    store = TestBed.inject(DashboardStore);
  });

  afterEach(() => {
    httpMock.verify();
  });

  function bootstrapSignedIn() {
    const boot = store.bootstrap();
    httpMock.expectOne("/api/v1/auth/session").flush({
      authenticated: true,
      user_id: "usr_1",
      email: "alice@example.org",
      is_staff: false,
      auth_method: "django_session",
    });
    httpMock.expectOne("/api/v1/companies?active_only=true").flush([
      { id: "stripe", name: "Stripe", career_url: "https://stripe.com/jobs", is_active: true },
      { id: "mozilla", name: "Mozilla", career_url: "https://job-boards.greenhouse.io/mozilla", is_active: true },
    ]);
    httpMock
      .expectOne("/api/v1/subscriptions?active_only=true&limit=500&user_id=usr_1")
      .flush([]);
    return boot;
  }

  it("debounces search by 200 ms, skips duplicate trimmed queries, and cancels stale responses via switchMap", fakeAsync(() => {
    bootstrapSignedIn();
    tick();

    const fixture = TestBed.createComponent(DashboardComponent);
    const component = fixture.componentInstance;
    fixture.detectChanges();

    // Rapid typing within 150 ms must not send any request yet
    component.searchControl.setValue("S");
    tick(50);
    component.searchControl.setValue("St");
    tick(50);
    component.searchControl.setValue("Str");
    tick(199);
    httpMock.expectNone((req) => req.url.includes("q="));

    // At 200 ms, exactly ONE search request fires for "Str"
    tick(1);
    const req1 = httpMock.expectOne("/api/v1/companies?active_only=true&q=Str");
    expect(req1.cancelled).toBeFalse();

    // While "Str" is still slow/in-flight, user types "Moz" -> after 200 ms, "Str" MUST be cancelled!
    component.searchControl.setValue("Moz");
    tick(200);
    expect(req1.cancelled).toBeTrue();

    const req2 = httpMock.expectOne("/api/v1/companies?active_only=true&q=Moz");
    req2.flush([
      { id: "mozilla", name: "Mozilla", career_url: "https://job-boards.greenhouse.io/mozilla", is_active: true },
    ]);
    tick();
    fixture.detectChanges();

    expect(component.searchResults().map((c) => c.id)).toEqual(["mozilla"]);

    // Repeated query with whitespace only -> distinctUntilChanged skips duplicate HTTP call
    // and keeps results visible instead of getting stuck on "Searching…"
    component.searchControl.setValue("  Moz  ");
    tick(250);
    fixture.detectChanges();
    httpMock.expectNone((req) => req.url.includes("q="));
    expect(component.searching()).toBeFalse();
    expect(fixture.nativeElement.textContent).toContain("Mozilla");
  }));

  it("subscribes and unsubscribes companies updating both sections immediately", fakeAsync(() => {
    bootstrapSignedIn();
    tick();

    const fixture = TestBed.createComponent(DashboardComponent);
    const component = fixture.componentInstance;
    fixture.detectChanges();

    expect(store.subscriptions().length).toBe(0);
    expect(store.discoverCompanies().length).toBe(2);

    const stripe = store.discoverCompanies().find((c) => c.id === "stripe")!;
    component.onToggleSubscription(stripe);
    tick();

    httpMock.expectOne("/api/v1/auth/csrf").flush({ csrf_token: "csrf-1", nonce: "n1" });
    const postSub = httpMock.expectOne("/api/v1/subscriptions");
    expect(postSub.request.method).toBe("POST");
    postSub.flush({
      id: "sub_99",
      user_id: "usr_1",
      company_id: "stripe",
      company_name: "Stripe",
      career_url: "https://stripe.com/jobs",
      is_active: true,
    });
    tick();
    fixture.detectChanges();

    expect(store.subscriptions().map((c) => c.id)).toEqual(["stripe"]);
    expect(store.discoverCompanies().map((c) => c.id)).toEqual(["mozilla"]);

    // Now unsubscribe
    component.onToggleSubscription(stripe);
    tick();

    httpMock.expectOne("/api/v1/auth/csrf").flush({ csrf_token: "csrf-2", nonce: "n2" });
    const delSub = httpMock.expectOne("/api/v1/subscriptions/sub_99");
    expect(delSub.request.method).toBe("DELETE");
    delSub.flush({ deleted: true, subscription_id: "sub_99" });
    tick();
    fixture.detectChanges();

    expect(store.subscriptions().length).toBe(0);
    expect(store.discoverCompanies().map((c) => c.id)).toContain("stripe");
  }));
});

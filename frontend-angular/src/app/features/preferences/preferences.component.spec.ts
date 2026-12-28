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
import { PreferencesComponent } from "./preferences.component";

describe("PreferencesComponent (Reactive Forms & Notification Controls)", () => {
  let httpMock: HttpTestingController;
  let store: DashboardStore;

  const initialProfile = {
    id: "usr_1",
    email: "alice@example.org",
    display_name: "Alice",
    timezone: "America/New_York",
    digest_hour: 10,
    new_subscriber_policy: "only_new" as const,
    is_active: true,
    followed_company_ids: ["stripe"],
    target_titles: ["Software Engineer"],
    locations: ["Toronto"],
    target_employment_type: ["Full-time"],
    notification_turned_on: true,
    last_notified_at: null,
  };

  beforeEach(async () => {
    await TestBed.configureTestingModule({
      imports: [PreferencesComponent],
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

    const boot = store.bootstrap();
    httpMock.expectOne("/api/v1/auth/session").flush({
      authenticated: true,
      user_id: "usr_1",
      email: "alice@example.org",
      is_staff: false,
      auth_method: "django_session",
    });
    httpMock.expectOne("/api/v1/companies?active_only=true").flush([]);
    httpMock
      .expectOne("/api/v1/subscriptions?active_only=true&limit=500&user_id=usr_1")
      .flush([]);
    await boot;
  });

  afterEach(() => {
    httpMock.verify();
  });

  it("loads editable preferences, updates titles/locations/employment types, and preserves them when turning off notifications", fakeAsync(() => {
    const fixture = TestBed.createComponent(PreferencesComponent);
    const component = fixture.componentInstance;
    fixture.detectChanges();

    httpMock.expectOne("/api/v1/users/usr_1").flush(initialProfile);
    tick();
    fixture.detectChanges();

    expect(component.form.controls.displayName.value).toBe("Alice");
    expect(component.targetTitles()).toEqual(["Software Engineer"]);
    expect(component.locations()).toEqual(["Toronto"]);
    expect(component.employmentTypes()).toEqual(["Full-time"]);
    expect(component.form.controls.notificationTurnedOn.value).toBeTrue();

    // Edit preferences: add title, add location, toggle Co-op, turn off email alerts
    component.addTitle("Backend Engineer");
    component.addLocation("Remote");
    component.toggleEmploymentType("Co-op");
    component.form.controls.notificationTurnedOn.setValue(false);
    component.form.controls.digestHour.setValue(14);

    component.save();
    tick();

    httpMock.expectOne("/api/v1/auth/csrf").flush({ csrf_token: "csrf-pref", nonce: "n" });
    const patch = httpMock.expectOne("/api/v1/users/usr_1");
    expect(patch.request.method).toBe("PATCH");
    expect(patch.request.headers.get("X-CSRFToken")).toBe("csrf-pref");
    expect(patch.request.body).toEqual({
      display_name: "Alice",
      timezone: "America/New_York",
      digest_hour: 14,
      new_subscriber_policy: "only_new",
      target_titles: ["Software Engineer", "Backend Engineer"],
      locations: ["Toronto", "Remote"],
      target_employment_type: ["Full-time", "Co-op"],
      notification_turned_on: false,
    });
    patch.flush({ ...initialProfile, ...patch.request.body });
    tick();

    // Preferences remain intact even while notifications are turned off
    expect(store.profile()?.notification_turned_on).toBeFalse();
    expect(store.profile()?.target_titles).toEqual(["Software Engineer", "Backend Engineer"]);
    expect(store.profile()?.target_employment_type).toEqual(["Full-time", "Co-op"]);
  }));

  it("blocks saving when Reactive Form validation fails", fakeAsync(() => {
    const fixture = TestBed.createComponent(PreferencesComponent);
    const component = fixture.componentInstance;
    fixture.detectChanges();

    httpMock.expectOne("/api/v1/users/usr_1").flush(initialProfile);
    tick();

    component.form.controls.digestHour.setValue(25);
    expect(component.form.invalid).toBeTrue();
    component.save();
    tick();
    httpMock.expectNone("/api/v1/auth/csrf");
  }));
  it("keeps defaults from overwriting settings when loading fails", fakeAsync(() => {
    const fixture = TestBed.createComponent(PreferencesComponent);
    fixture.detectChanges();
    httpMock.expectOne("/api/v1/users/usr_1").flush({}, {status: 400, statusText: "Bad request"});
    tick();
    fixture.detectChanges();
    expect(fixture.nativeElement.querySelector("form")).toBeNull();
    fixture.componentInstance.save();
    httpMock.expectNone("/api/v1/auth/csrf");
    fixture.componentInstance.load();
    httpMock.expectOne("/api/v1/users/usr_1").flush(initialProfile);
    tick();
    expect(fixture.componentInstance.ready()).toBeTrue();
  }));
});

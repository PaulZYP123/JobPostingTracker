import { provideHttpClient } from "@angular/common/http";
import {
  HttpTestingController,
  provideHttpClientTesting,
} from "@angular/common/http/testing";
import { fakeAsync, TestBed, tick } from "@angular/core/testing";
import { MatDialogRef } from "@angular/material/dialog";
import { provideNoopAnimations } from "@angular/platform-browser/animations";

import { ApiClientService, API_BASE_URL, GOOGLE_CLIENT_ID } from "../../core/api-client.service";
import { DashboardStore } from "../../core/dashboard.store";
import { SignInDialogComponent } from "./sign-in-dialog.component";

describe("SignInDialogComponent (Google ID Token & Owner Account-Link Confirmation)", () => {
  let httpMock: HttpTestingController;
  let dialogRefSpy: jasmine.SpyObj<MatDialogRef<SignInDialogComponent>>;
  let store: DashboardStore;

  beforeEach(async () => {
    dialogRefSpy = jasmine.createSpyObj("MatDialogRef", ["close"]);
    await TestBed.configureTestingModule({
      imports: [SignInDialogComponent],
      providers: [
        provideNoopAnimations(),
        provideHttpClient(),
        provideHttpClientTesting(),
        { provide: API_BASE_URL, useValue: "/api/v1" },
        { provide: GOOGLE_CLIENT_ID, useValue: "test-google-client-id" },
        { provide: MatDialogRef, useValue: dialogRefSpy },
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

  it("requires explicit owner confirmation before linking an existing account and completes on confirm", fakeAsync(() => {
    const fixture = TestBed.createComponent(SignInDialogComponent);
    const component = fixture.componentInstance;

    // Stub GSI button initialization so no external script fetch occurs in unit test
    spyOn(component as unknown as { initGoogleButton: () => Promise<void> }, "initGoogleButton")
      .and.callFake(async () => {
        component.setChallengeForTest({ csrfToken: "csrf-init", nonce: "nonce-init" });
      });

    fixture.detectChanges();
    tick();

    // Submit Google credential -> backend returns 409 account_link_confirmation_required
    component.handleGoogleCredential("fake-google-id-token");
    tick();

    const loginReq = httpMock.expectOne("/api/v1/auth/session");
    expect(loginReq.request.method).toBe("POST");
    expect(loginReq.request.headers.get("X-CSRFToken")).toBe("csrf-init");
    loginReq.flush(
      {
        authenticated: false,
        link_confirmation_required: true,
        error_code: "account_link_confirmation_required",
        detail: "Confirm ownership to link existing account.",
        email: "existing@example.org",
        link_token: "tok-confirm-99",
        csrf_token: "csrf-confirm-99",
      },
      { status: 409, statusText: "Conflict" },
    );
    tick();
    fixture.detectChanges();

    // User is NOT signed in yet; confirmation prompt is visible
    expect(store.user()).toBeNull();
    expect(component.pendingLink()?.email).toBe("existing@example.org");
    expect(dialogRefSpy.close).not.toHaveBeenCalled();
    expect(fixture.nativeElement.textContent).toContain("existing@example.org");

    // Owner clicks Confirm & Link Existing Account
    component.confirmPendingLink();
    tick();

    const confirmReq = httpMock.expectOne("/api/v1/auth/session");
    expect(confirmReq.request.method).toBe("POST");
    expect(confirmReq.request.headers.get("X-CSRFToken")).toBe("csrf-confirm-99");
    expect(confirmReq.request.body).toEqual({
      confirm_link: true,
      link_token: "tok-confirm-99",
    });
    confirmReq.flush({
      authenticated: true,
      user_id: "usr_existing",
      email: "existing@example.org",
      is_staff: false,
      auth_method: "django_session",
      csrf_token: "csrf-done",
      linked_existing_account: true,
    });
    tick();

    // Store reloads dashboard cleanly after confirmed login
    httpMock.expectOne("/api/v1/auth/session").flush({
      authenticated: true,
      user_id: "usr_existing",
      email: "existing@example.org",
      is_staff: false,
      auth_method: "django_session",
    });
    httpMock.expectOne("/api/v1/companies?active_only=true").flush([]);
    httpMock
      .expectOne("/api/v1/subscriptions?active_only=true&limit=500&user_id=usr_existing")
      .flush([]);
    tick();

    expect(store.user()?.id).toBe("usr_existing");
    expect(dialogRefSpy.close).toHaveBeenCalledWith(true);
  }));
});

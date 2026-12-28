import { provideHttpClient } from "@angular/common/http";
import {
  HttpTestingController,
  provideHttpClientTesting,
} from "@angular/common/http/testing";
import { fakeAsync, TestBed, tick } from "@angular/core/testing";
import { MAT_DIALOG_DATA, MatDialogRef } from "@angular/material/dialog";
import { provideNoopAnimations } from "@angular/platform-browser/animations";

import { ApiClientService, API_BASE_URL } from "../../core/api-client.service";
import { DashboardStore } from "../../core/dashboard.store";
import { AddCompanyDialogComponent } from "./add-company-dialog.component";

describe("AddCompanyDialogComponent (Company Discovery & Reactive Forms)", () => {
  let httpMock: HttpTestingController;
  let store: DashboardStore;
  let dialogRefSpy: jasmine.SpyObj<MatDialogRef<AddCompanyDialogComponent>>;

  beforeEach(async () => {
    sessionStorage.clear();
    dialogRefSpy = jasmine.createSpyObj("MatDialogRef", ["close"]);

    await TestBed.configureTestingModule({
      imports: [AddCompanyDialogComponent],
      providers: [
        provideNoopAnimations(),
        provideHttpClient(),
        provideHttpClientTesting(),
        { provide: API_BASE_URL, useValue: "/api/v1" },
        { provide: MatDialogRef, useValue: dialogRefSpy },
        { provide: MAT_DIALOG_DATA, useValue: { initialName: "Northwind" } },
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
    sessionStorage.clear();
    httpMock.verify();
  });

  it("rejects malformed career URLs in Manual Entry before making any API call", () => {
    const fixture = TestBed.createComponent(AddCompanyDialogComponent);
    const component = fixture.componentInstance;
    fixture.detectChanges();

    component.setMode("manual");
    component.form.controls.name.setValue("Example Co");
    component.form.controls.url.setValue("ftp://bad-scheme.example/jobs");
    expect(component.form.invalid).toBeTrue();

    component.submit();
    httpMock.expectNone("/api/v1/auth/csrf");

    component.form.controls.url.setValue("https://user:pass@example.org/jobs");
    expect(component.form.invalid).toBeTrue();

    component.form.controls.url.setValue("https://example.org/careers");
    expect(component.form.valid).toBeTrue();
  });

  it("runs AI discovery, polls until review, shows existing match, confirms & subscribes", fakeAsync(() => {
    const fixture = TestBed.createComponent(AddCompanyDialogComponent);
    const component = fixture.componentInstance;
    fixture.detectChanges();

    expect(component.form.controls.name.value).toBe("Northwind");
    component.submit();
    tick();

    httpMock.expectOne("/api/v1/auth/csrf").flush({ csrf_token: "csrf-d1", nonce: "n" });
    const createReq = httpMock.expectOne("/api/v1/discovery/tasks");
    expect(createReq.request.method).toBe("POST");
    expect(createReq.request.body).toEqual({ name: "Northwind" });
    createReq.flush({ id: "disc_42", name: "Northwind", status: "Queued" }, { status: 202, statusText: "Accepted" });
    tick();

    // Pending task persisted in sessionStorage for reload resume
    expect(sessionStorage.getItem("jpt.task.angular.usr_1")).toContain("disc_42");

    // First poll returns Processing
    httpMock
      .expectOne("/api/v1/discovery/tasks/disc_42")
      .flush({ id: "disc_42", name: "Northwind", status: "Processing" });
    tick(500);

    // Second poll returns Awaiting confirmation with existing career site
    httpMock.expectOne("/api/v1/discovery/tasks/disc_42").flush({
      id: "disc_42",
      name: "Northwind",
      status: "Awaiting confirmation",
      review: {
        name: "Northwind Labs",
        url: "https://northwind.example.org/careers",
        existing_id: "northwind",
      },
    });
    tick();
    fixture.detectChanges();

    expect(component.review()?.existingId).toBe("northwind");
    expect(component.review()?.url).toBe("https://northwind.example.org/careers");

    // Confirm & subscribe
    component.confirm();
    tick();

    httpMock.expectOne("/api/v1/auth/csrf").flush({ csrf_token: "csrf-d2", nonce: "n2" });
    const confirmReq = httpMock.expectOne("/api/v1/discovery/tasks/disc_42/confirm");
    expect(confirmReq.request.method).toBe("POST");
    confirmReq.flush({
      id: "northwind",
      name: "Northwind Labs",
      career_url: "https://northwind.example.org/careers",
      is_active: true,
    });
    tick();

    // Sync subscriptions after confirm
    httpMock
      .expectOne("/api/v1/subscriptions?active_only=true&limit=500&user_id=usr_1")
      .flush([
        {
          id: "sub_nw",
          user_id: "usr_1",
          company_id: "northwind",
          company_name: "Northwind Labs",
          career_url: "https://northwind.example.org/careers",
          is_active: true,
        },
      ]);
    tick();

    expect(sessionStorage.getItem("jpt.task.angular.usr_1")).toBeNull();
    expect(dialogRefSpy.close).toHaveBeenCalledWith(
      jasmine.objectContaining({ id: "northwind", name: "Northwind Labs" }),
    );
  }));
});

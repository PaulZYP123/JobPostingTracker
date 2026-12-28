import { CommonModule } from "@angular/common";
import { Component, computed, DestroyRef, inject, OnInit, signal } from "@angular/core";
import { takeUntilDestroyed } from "@angular/core/rxjs-interop";
import { FormControl, ReactiveFormsModule } from "@angular/forms";
import { MatButtonModule } from "@angular/material/button";
import { MatCardModule } from "@angular/material/card";
import { MatChipsModule } from "@angular/material/chips";
import { MatDialog, MatDialogModule } from "@angular/material/dialog";
import { MatFormFieldModule } from "@angular/material/form-field";
import { MatIconModule } from "@angular/material/icon";
import { MatInputModule } from "@angular/material/input";
import { MatProgressBarModule } from "@angular/material/progress-bar";
import { MatSnackBar, MatSnackBarModule } from "@angular/material/snack-bar";
import { ActivatedRoute, RouterLink } from "@angular/router";
import { of } from "rxjs";
import {
  catchError,
  debounceTime,
  distinctUntilChanged,
  map,
  switchMap,
  tap,
} from "rxjs/operators";

import { ApiClientService } from "../../core/api-client.service";
import { DashboardStore } from "../../core/dashboard.store";
import { Company, SessionExpiredError } from "../../core/models";
import { AddCompanyDialogComponent } from "../discovery/add-company-dialog.component";
import { CompanyCardComponent } from "./company-card.component";

@Component({
  selector: "jpt-dashboard",
  standalone: true,
  imports: [
    CommonModule,
    ReactiveFormsModule,
    RouterLink,
    MatButtonModule,
    MatCardModule,
    MatChipsModule,
    MatDialogModule,
    MatFormFieldModule,
    MatIconModule,
    MatInputModule,
    MatProgressBarModule,
    MatSnackBarModule,
    CompanyCardComponent,
  ],
  template: `
    <section class="hero">
      <div class="hero-copy">
        <h1>Track companies</h1>
        <p>
          Follow career pages, customize target job titles, locations and employment types,
          and receive focused email alerts when new roles open.
        </p>
      </div>

      <div class="hero-tools">
        <div class="search-shell">
          <mat-form-field class="search-field" appearance="outline" subscriptSizing="dynamic">
            <mat-icon matPrefix>search</mat-icon>
            <input
              matInput
              type="search"
              [formControl]="searchControl"
              placeholder="Search for a company…"
              aria-label="Search companies"
              (focus)="searchOpen.set(true)"
            />
            @if (searchControl.value) {
              <button
                matSuffix
                mat-icon-button
                type="button"
                aria-label="Clear search"
                (click)="clearSearch()"
              >
                <mat-icon>close</mat-icon>
              </button>
            }
          </mat-form-field>

          @if (searchOpen() && trimmedQuery()) {
            <mat-card class="search-results-panel" appearance="outlined">
              @if (searching()) {
                <div class="search-status">Searching…</div>
              } @else if (searchError()) {
                <div class="search-error" role="alert">
                  <span>{{ searchError() }}</span>
                  <button mat-button color="primary" type="button" (click)="retrySearch()">
                    Retry
                  </button>
                </div>
              } @else if (filteredSearchResults().length) {
                <div class="search-list">
                  @for (company of filteredSearchResults(); track company.id) {
                    <jpt-company-card
                      [company]="company"
                      [subscribed]="false"
                      [busy]="!!store.busyKey()"
                      [saving]="store.busyKey() === company.id"
                      (toggle)="onToggleSubscription($event)"
                    ></jpt-company-card>
                  }
                </div>
              } @else {
                <div class="search-status">
                  No matching companies found for "{{ trimmedQuery() }}".
                </div>
              }

              <div class="search-footer">
                <button
                  mat-button
                  color="primary"
                  type="button"
                  (click)="openAddCompany(trimmedQuery())"
                >
                  <mat-icon>add_business</mat-icon>
                  Add New Company
                </button>
              </div>
            </mat-card>
          }
        </div>

        <button
          mat-flat-button
          color="primary"
          type="button"
          class="add-company-btn"
          [disabled]="!!store.busyKey()"
          (click)="openAddCompany(trimmedQuery())"
        >
          <mat-icon>add</mat-icon>
          Add Company
        </button>

        @if (store.user()) {
          <a mat-stroked-button routerLink="/preferences" class="prefs-btn">
            <mat-icon>tune</mat-icon>
            Preferences
          </a>
        }
      </div>
    </section>

    @if (store.error()) {
      <mat-card class="error-banner" role="alert" appearance="outlined">
        <mat-icon color="warn">error_outline</mat-icon>
        <span>{{ store.error() }}</span>
        <button
          mat-stroked-button
          color="primary"
          type="button"
          [disabled]="!!store.busyKey()"
          (click)="reloadAll()"
        >
          Reload
        </button>
      </mat-card>
    }

    @if (store.listsLoading()) {
      <div class="loading-bar" role="status">
        <mat-progress-bar mode="indeterminate"></mat-progress-bar>
        <p>Loading companies…</p>
      </div>
    } @else {
      @if (store.user() && showSubscriptions()) {
        <section class="section-block" aria-label="My Subscriptions">
          <div class="section-header">
            <h2>
              <mat-icon class="section-icon">notifications_active</mat-icon>
              <span>My Subscriptions</span>
              <span class="count-pill">{{ store.subscriptions().length }}</span>
            </h2>
            <button
              mat-button
              type="button"
              [attr.aria-expanded]="!subscriptionsCollapsed()"
              (click)="subscriptionsCollapsed.set(!subscriptionsCollapsed())"
            >
              <mat-icon>
                {{ subscriptionsCollapsed() ? "expand_more" : "expand_less" }}
              </mat-icon>
              {{ subscriptionsCollapsed() ? "Expand" : "Collapse" }}
            </button>
          </div>

          @if (!subscriptionsCollapsed()) {
            @if (store.subscriptions().length) {
              <div class="company-grid">
                @for (company of store.subscriptions(); track company.id) {
                  <jpt-company-card
                    [company]="company"
                    [subscribed]="true"
                    [busy]="!!store.busyKey()"
                    [saving]="store.busyKey() === company.id"
                    (toggle)="onToggleSubscription($event)"
                  ></jpt-company-card>
                }
              </div>
            } @else {
              <p class="empty-note">
                You are not following any companies yet. Subscribe below or click Add Company.
              </p>
            }
          }
        </section>
      }

      @if (showDiscover()) {
        <section class="section-block" aria-label="Discover Companies">
          <div class="section-header">
            <h2>
              <mat-icon class="section-icon">explore</mat-icon>
              <span>Discover Companies</span>
              <span class="count-pill">{{ store.discoverCompanies().length }}</span>
            </h2>
            <button
              mat-button
              color="primary"
              type="button"
              [disabled]="!!store.busyKey()"
              (click)="store.refreshDiscover()"
            >
              <mat-icon>refresh</mat-icon>
              {{ store.busyKey() === "refresh" ? "Refreshing…" : "Refresh" }}
            </button>
          </div>

          @if (store.discoverCompanies().length) {
            <div class="company-grid">
              @for (company of store.discoverCompanies(); track company.id) {
                <jpt-company-card
                  [company]="company"
                  [subscribed]="false"
                  [busy]="!!store.busyKey()"
                  [saving]="store.busyKey() === company.id"
                  (toggle)="onToggleSubscription($event)"
                ></jpt-company-card>
              }
            </div>
          } @else {
            <p class="empty-note">No more companies to show. Use Add Company to discover a new site.</p>
          }
        </section>
      }
    }
  `,
  styles: [
    `
      .hero {
        background: linear-gradient(135deg, #eaf3ff 0%, #f4f8ff 100%);
        border: 1px solid #d8e7ff;
        border-radius: 18px;
        padding: 28px 32px;
        margin-top: 28px;
      }
      .hero h1 {
        margin: 0 0 6px;
        font-size: clamp(26px, 3vw, 34px);
        letter-spacing: -1px;
      }
      .hero p {
        margin: 0;
        color: var(--jpt-muted);
        max-width: 680px;
      }
      .hero-tools {
        margin-top: 22px;
        display: flex;
        align-items: center;
        gap: 12px;
        flex-wrap: wrap;
      }
      .search-shell {
        position: relative;
        flex: 1;
        min-width: 260px;
        max-width: 560px;
      }
      .search-field {
        width: 100%;
        background: #ffffff;
        border-radius: 8px;
      }
      .search-results-panel {
        position: absolute;
        left: 0;
        right: 0;
        top: calc(100% + 6px);
        z-index: 40;
        max-height: 50vh;
        overflow: auto;
        padding: 12px;
        box-shadow: 0 14px 40px rgba(19, 41, 82, 0.16);
      }
      .search-list {
        display: grid;
        gap: 8px;
      }
      .search-status,
      .search-error {
        padding: 8px 4px;
        color: var(--jpt-muted);
        font-size: 14px;
        display: flex;
        align-items: center;
        justify-content: space-between;
      }
      .search-error {
        color: var(--jpt-danger-ink);
      }
      .search-footer {
        margin-top: 8px;
        padding-top: 8px;
        border-top: 1px solid var(--jpt-border);
      }
      .add-company-btn,
      .prefs-btn {
        height: 48px;
      }
      .error-banner {
        margin-top: 20px;
        padding: 14px 18px;
        display: flex;
        align-items: center;
        gap: 12px;
        border-color: #f3c4be;
        background: var(--jpt-danger-bg);
        color: var(--jpt-danger-ink);
      }
      .error-banner button {
        margin-left: auto;
      }
      .loading-bar {
        margin-top: 28px;
        color: var(--jpt-muted);
      }
      .section-block {
        margin-top: 32px;
      }
      .section-header {
        display: flex;
        align-items: center;
        justify-content: space-between;
        margin-bottom: 14px;
        gap: 12px;
      }
      .section-header h2 {
        margin: 0;
        display: flex;
        align-items: center;
        gap: 8px;
        font-size: 20px;
        font-weight: 700;
        letter-spacing: -0.4px;
      }
      .section-icon {
        color: var(--jpt-primary);
      }
      .count-pill {
        display: inline-grid;
        place-items: center;
        min-width: 26px;
        height: 24px;
        padding: 0 8px;
        border-radius: 999px;
        background: var(--jpt-primary-soft);
        color: var(--jpt-primary);
        font-size: 13px;
        font-weight: 600;
      }
      .company-grid {
        display: grid;
        grid-template-columns: repeat(3, minmax(0, 1fr));
        gap: 14px;
      }
      .empty-note {
        color: var(--jpt-muted);
      }
      @media (max-width: 1100px) {
        .company-grid {
          grid-template-columns: repeat(2, minmax(0, 1fr));
        }
      }
      @media (max-width: 740px) {
        .hero {
          padding: 20px;
        }
        .company-grid {
          grid-template-columns: minmax(0, 1fr);
        }
      }
    `,
  ],
})
export class DashboardComponent implements OnInit {
  private readonly destroyRef = inject(DestroyRef);
  private readonly route = inject(ActivatedRoute);
  private readonly api = inject(ApiClientService);
  private readonly dialog = inject(MatDialog);
  private readonly snackBar = inject(MatSnackBar);

  readonly store = inject(DashboardStore);

  readonly searchControl = new FormControl("", { nonNullable: true });
  readonly trimmedQuery = signal("");
  readonly searchOpen = signal(false);
  readonly searching = signal(false);
  readonly searchError = signal("");
  readonly searchResults = signal<Company[]>([]);
  readonly subscriptionsCollapsed = signal(false);
  readonly activeSection = signal<"all" | "subscriptions" | "discover">("all");
  private lastCompletedQuery = "";

  readonly showSubscriptions = computed(
    () => this.activeSection() === "all" || this.activeSection() === "subscriptions",
  );
  readonly showDiscover = computed(
    () => this.activeSection() === "all" || this.activeSection() === "discover",
  );
  readonly filteredSearchResults = computed(() => {
    const subscribed = this.store.subscribedIds();
    return this.searchResults().filter((c) => !subscribed.has(c.id));
  });

  ngOnInit(): void {
    const section = this.route.snapshot.data["section"] as
      | "all"
      | "subscriptions"
      | "discover"
      | undefined;
    if (section) {
      this.activeSection.set(section);
    }

    // 200 ms RxJS debounce + distinctUntilChanged + switchMap stale-response cancellation
    this.searchControl.valueChanges
      .pipe(
        map((raw) => raw.trim()),
        distinctUntilChanged(),
        tap((trimmed) => {
          this.trimmedQuery.set(trimmed);
          this.searchError.set("");
          if (!trimmed) {
            this.lastCompletedQuery = "";
            this.searching.set(false);
            this.searchResults.set([]);
          } else {
            this.searchOpen.set(true);
            this.searching.set(trimmed !== this.lastCompletedQuery);
          }
        }),
        debounceTime(200),
        distinctUntilChanged(),
        switchMap((query) => {
          if (!query) {
            return of<Company[]>([]);
          }
          if (query === this.lastCompletedQuery && !this.searchError()) {
            this.searching.set(false);
            return of(this.searchResults());
          }
          this.searching.set(true);
          return this.api.getCompanies(query).pipe(
            tap(() => {
              this.lastCompletedQuery = query;
            }),
            catchError((err: unknown) => {
              this.lastCompletedQuery = "";
              if (err instanceof SessionExpiredError) {
                this.store.handleSessionExpired(err.message);
              } else {
                this.searchError.set(
                  err instanceof Error ? err.message : "Company search failed.",
                );
              }
              return of<Company[]>([]);
            }),
          );
        }),
        takeUntilDestroyed(this.destroyRef),
      )
      .subscribe((companies) => {
        this.searching.set(false);
        this.searchResults.set(companies);
      });
  }

  clearSearch(): void {
    this.lastCompletedQuery = "";
    this.searchControl.setValue("");
    this.searchOpen.set(false);
    this.searchResults.set([]);
    this.searchError.set("");
  }

  retrySearch(): void {
    const current = this.searchControl.value.trim();
    if (!current) {
      return;
    }
    this.searchError.set("");
    this.searching.set(true);
    this.api
      .getCompanies(current)
      .pipe(takeUntilDestroyed(this.destroyRef))
      .subscribe({
        next: (rows) => {
          this.searching.set(false);
          this.searchResults.set(rows);
        },
        error: (err: unknown) => {
          this.searching.set(false);
          this.searchError.set(err instanceof Error ? err.message : "Company search failed.");
        },
      });
  }

  reloadAll(): void {
    void this.store.bootstrap(true);
  }

  async onToggleSubscription(company: Company): Promise<void> {
    if (!this.store.user()) {
      this.store.promptSignIn();
      return;
    }
    const currentlySubscribed = this.store.isSubscribed(company.id);
    try {
      if (currentlySubscribed) {
        await this.store.unsubscribe(company);
        this.snackBar.open(`Unsubscribed from ${company.name}`, "Dismiss", { duration: 2500 });
      } else {
        await this.store.subscribe(company);
        this.clearSearch();
        this.snackBar.open(`Subscribed to ${company.name}`, "Dismiss", { duration: 2500 });
      }
    } catch {
      // Errors handled and surfaced in DashboardStore
    }
  }

  openAddCompany(initialName = ""): void {
    if (!this.store.user()) {
      this.store.promptSignIn();
      return;
    }
    this.searchOpen.set(false);
    const ref = this.dialog.open(AddCompanyDialogComponent, {
      width: "520px",
      maxWidth: "95vw",
      data: { initialName },
    });
    ref.afterClosed().subscribe((created?: Company) => {
      if (created) {
        this.clearSearch();
        this.snackBar.open(`Subscribed to ${created.name}`, "Dismiss", { duration: 3000 });
      }
    });
  }
}

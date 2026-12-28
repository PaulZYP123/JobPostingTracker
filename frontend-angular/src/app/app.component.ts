import { CommonModule } from "@angular/common";
import { Component, effect, OnInit } from "@angular/core";
import { MatButtonModule } from "@angular/material/button";
import { MatDialog, MatDialogModule } from "@angular/material/dialog";
import { MatDividerModule } from "@angular/material/divider";
import { MatIconModule } from "@angular/material/icon";
import { MatMenuModule } from "@angular/material/menu";
import { MatSnackBar, MatSnackBarModule } from "@angular/material/snack-bar";
import { MatToolbarModule } from "@angular/material/toolbar";
import { RouterLink, RouterLinkActive, RouterOutlet } from "@angular/router";

import { DashboardStore } from "./core/dashboard.store";
import { Company } from "./core/models";
import { SignInDialogComponent } from "./features/auth/sign-in-dialog.component";
import { AddCompanyDialogComponent } from "./features/discovery/add-company-dialog.component";

@Component({
  selector: "jpt-root",
  standalone: true,
  imports: [
    CommonModule,
    RouterLink,
    RouterLinkActive,
    RouterOutlet,
    MatToolbarModule,
    MatButtonModule,
    MatIconModule,
    MatMenuModule,
    MatDividerModule,
    MatDialogModule,
    MatSnackBarModule,
  ],
  template: `
    <mat-toolbar class="app-header">
      <div class="jpt-container header-row">
        <a class="brand" routerLink="/">
          <span class="brand-badge" aria-hidden="true">
            <mat-icon>work</mat-icon>
          </span>
          <span class="brand-name">JobPostingTracker</span>
        </a>

        <nav class="nav-links" aria-label="Primary navigation">
          <a
            mat-button
            routerLink="/"
            routerLinkActive="nav-active"
            [routerLinkActiveOptions]="{ exact: true }"
          >
            Dashboard
          </a>
          <a mat-button routerLink="/discover" routerLinkActive="nav-active">Discover</a>
          @if (store.user()) {
            <a mat-button routerLink="/subscriptions" routerLinkActive="nav-active">
              Subscriptions ({{ store.subscriptions().length }})
            </a>
            <a mat-button routerLink="/preferences" routerLinkActive="nav-active">
              Preferences
            </a>
          }
        </nav>

        <div class="header-actions">
          @if (store.user(); as account) {
            <button
              mat-stroked-button
              class="profile-btn"
              [matMenuTriggerFor]="profileMenu"
              (menuOpened)="onProfileMenuOpened()"
              aria-label="Account menu"
            >
              <span class="avatar">{{ initials(account.name) }}</span>
              <span class="user-label">{{ account.email }}</span>
              <mat-icon>expand_more</mat-icon>
            </button>
            <mat-menu #profileMenu="matMenu">
              <div class="menu-email">{{ account.email }}</div>
              <mat-divider></mat-divider>
              <a mat-menu-item routerLink="/preferences">
                <mat-icon>tune</mat-icon>
                <span>Job Preferences</span>
              </a>
              <button
                mat-menu-item
                [disabled]="!!store.busyKey() || !store.profile()"
                (click)="onQuickToggleAlerts()"
              >
                <mat-icon>
                  {{ store.profile()?.notification_turned_on ? "notifications_off" : "notifications_active" }}
                </mat-icon>
                <span>
                  @if (!store.profile()) {
                    Loading alert setting…
                  } @else if (store.profile()?.notification_turned_on) {
                    Turn off email alerts
                  } @else {
                    Turn on email alerts
                  }
                </span>
              </button>
              <mat-divider></mat-divider>
              <button mat-menu-item [disabled]="!!store.busyKey()" (click)="onSignOut()">
                <mat-icon>logout</mat-icon>
                <span>Sign Out</span>
              </button>
            </mat-menu>
          } @else {
            <button
              mat-flat-button
              color="primary"
              [disabled]="!store.sessionReady()"
              (click)="openSignInDialog()"
            >
              {{ store.sessionReady() ? "Sign In" : "Checking session…" }}
            </button>
          }
        </div>
      </div>
    </mat-toolbar>

    <main class="jpt-container main-shell">
      <router-outlet></router-outlet>
    </main>

    <footer class="site-footer">
      <div class="jpt-container footer-row">
        <span>JobPostingTracker V6 · Angular Dashboard</span>
        <a href="/privacy/">Privacy Policy</a>
      </div>
    </footer>
  `,
  styles: [
    `
      .app-header {
        background: var(--jpt-surface);
        border-bottom: 1px solid var(--jpt-border);
        height: 72px;
        position: sticky;
        top: 0;
        z-index: 100;
      }
      .header-row {
        display: flex;
        align-items: center;
        gap: 16px;
        height: 100%;
      }
      .brand {
        display: inline-flex;
        align-items: center;
        gap: 10px;
        text-decoration: none;
        color: var(--jpt-ink);
        font-weight: 700;
        font-size: 19px;
        letter-spacing: -0.5px;
      }
      .brand-badge {
        display: inline-grid;
        place-items: center;
        width: 36px;
        height: 36px;
        border-radius: 10px;
        background: var(--jpt-primary);
        color: #ffffff;
      }
      .nav-links {
        display: flex;
        align-items: center;
        gap: 4px;
        margin-left: 12px;
      }
      .nav-active {
        background: var(--jpt-primary-soft);
        color: var(--jpt-primary) !important;
      }
      .header-actions {
        margin-left: auto;
        display: flex;
        align-items: center;
        gap: 8px;
      }
      .profile-btn {
        border-radius: 999px !important;
        padding-left: 6px !important;
      }
      .avatar {
        display: inline-grid;
        place-items: center;
        width: 28px;
        height: 28px;
        border-radius: 999px;
        background: var(--jpt-primary-soft);
        color: var(--jpt-primary);
        font-weight: 700;
        font-size: 12px;
        margin-right: 8px;
      }
      .user-label {
        max-width: 190px;
        overflow: hidden;
        text-overflow: ellipsis;
        white-space: nowrap;
        font-size: 13px;
      }
      .menu-email {
        padding: 10px 16px;
        font-size: 13px;
        color: var(--jpt-muted);
      }
      .main-shell {
        min-height: calc(100vh - 140px);
        padding-bottom: 56px;
      }
      .site-footer {
        border-top: 1px solid var(--jpt-border);
        padding: 16px 0 24px;
        font-size: 13px;
        color: var(--jpt-muted);
      }
      .footer-row {
        display: flex;
        justify-content: space-between;
        align-items: center;
        gap: 12px;
      }
      @media (max-width: 820px) {
        .nav-links,
        .user-label {
          display: none;
        }
      }
    `,
  ],
})
export class AppComponent implements OnInit {
  private signInDialogOpen = false;
  private resumeDialogOpen = false;

  constructor(
    readonly store: DashboardStore,
    private readonly dialog: MatDialog,
    private readonly snackBar: MatSnackBar,
  ) {
    effect(() => {
      if (this.store.signInPrompted() && !this.signInDialogOpen) {
        this.openSignInDialog();
      }
    });

    effect(() => {
      const pending = this.store.pendingResumeTask();
      if (pending && this.store.user() && !this.resumeDialogOpen) {
        this.resumeDialogOpen = true;
        const ref = this.dialog.open(AddCompanyDialogComponent, {
          width: "520px",
          maxWidth: "95vw",
          data: { resumeTask: pending },
        });
        ref.afterClosed().subscribe((created?: Company) => {
          this.resumeDialogOpen = false;
          this.store.clearPendingResumeTask();
          if (created) {
            this.snackBar.open(`Subscribed to ${created.name}`, "Dismiss", { duration: 3000 });
          }
        });
      }
    });
  }

  ngOnInit(): void {
    void this.store.bootstrap();
  }

  initials(name: string): string {
    return name
      .split(/[\s._-]+/)
      .filter(Boolean)
      .map((part) => part[0].toUpperCase())
      .join("")
      .slice(0, 2) || "U";
  }

  openSignInDialog(): void {
    if (this.signInDialogOpen) {
      return;
    }
    this.signInDialogOpen = true;
    const ref = this.dialog.open(SignInDialogComponent, {
      width: "460px",
      maxWidth: "95vw",
    });
    ref.afterClosed().subscribe((signedIn?: boolean) => {
      this.signInDialogOpen = false;
      this.store.clearSignInPrompt();
      if (signedIn) {
        this.snackBar.open("Signed in with Google.", "Dismiss", { duration: 3000 });
      }
    });
  }

  onProfileMenuOpened(): void {
    void this.store.loadProfile();
  }

  async onQuickToggleAlerts(): Promise<void> {
    const current = this.store.profile();
    if (!current) {
      return;
    }
    try {
      const enabled = await this.store.toggleNotifications(!current.notification_turned_on);
      this.snackBar.open(
        enabled ? "Email alerts enabled." : "Email alerts disabled (preferences preserved).",
        "Dismiss",
        { duration: 3000 },
      );
    } catch {
      // Error surfaced via store.error()
    }
  }

  async onSignOut(): Promise<void> {
    try {
      await this.store.signOut();
      this.snackBar.open("Signed out.", "Dismiss", { duration: 2500 });
    } catch {
      // Error surfaced via store.error()
    }
  }
}

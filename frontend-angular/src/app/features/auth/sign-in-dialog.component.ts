import { CommonModule } from "@angular/common";
import {
  AfterViewInit,
  Component,
  ElementRef,
  Inject,
  NgZone,
  OnDestroy,
  Optional,
  signal,
  ViewChild,
} from "@angular/core";
import { MatButtonModule } from "@angular/material/button";
import { MatDialogModule, MatDialogRef } from "@angular/material/dialog";
import { MatIconModule } from "@angular/material/icon";
import { MatProgressSpinnerModule } from "@angular/material/progress-spinner";
import { firstValueFrom } from "rxjs";

import { ApiClientService, GOOGLE_CLIENT_ID } from "../../core/api-client.service";
import { DashboardStore } from "../../core/dashboard.store";
import {
  AuthChallenge,
  LinkConfirmationChallenge,
  LinkConfirmationRequiredError,
  runtimeConfig,
} from "../../core/models";

interface GoogleCredentialResponse {
  credential?: string;
}

interface GoogleAccountsId {
  initialize(config: {
    client_id: string;
    nonce: string;
    callback: (response: GoogleCredentialResponse) => void;
  }): void;
  renderButton(
    parent: HTMLElement,
    options: { theme?: string; size?: string; text?: string; width?: number },
  ): void;
}

declare global {
  interface Window {
    google?: {
      accounts?: {
        id?: GoogleAccountsId;
      };
    };
  }
}

let gsiScriptPromise: Promise<void> | null = null;

function loadGoogleIdentityScript(): Promise<void> {
  if (typeof window !== "undefined" && window.google?.accounts?.id) {
    return Promise.resolve();
  }
  if (gsiScriptPromise) {
    return gsiScriptPromise;
  }
  gsiScriptPromise = new Promise<void>((resolve, reject) => {
    const existing = document.querySelector<HTMLScriptElement>(
      'script[src="https://accounts.google.com/gsi/client"]',
    );
    if (existing) {
      existing.addEventListener("load", () => resolve(), { once: true });
      existing.addEventListener(
        "error",
        () => reject(new Error("Failed to load Google Sign-In.")),
        { once: true },
      );
      return;
    }
    const script = document.createElement("script");
    script.src = "https://accounts.google.com/gsi/client";
    script.async = true;
    script.defer = true;
    script.onload = () => resolve();
    script.onerror = () => {
      gsiScriptPromise = null;
      reject(new Error("Failed to load Google Sign-In."));
    };
    document.head.appendChild(script);
  });
  return gsiScriptPromise;
}

@Component({
  selector: "jpt-sign-in-dialog",
  standalone: true,
  imports: [
    CommonModule,
    MatDialogModule,
    MatButtonModule,
    MatIconModule,
    MatProgressSpinnerModule,
  ],
  template: `
    <div class="dialog-header">
      <h2 mat-dialog-title>
        {{ pendingLink() ? "Confirm Account Linking" : "Sign in to JobPostingTracker" }}
      </h2>
      <button
        mat-icon-button
        type="button"
        aria-label="Close"
        [disabled]="busy()"
        (click)="close()"
      >
        <mat-icon>close</mat-icon>
      </button>
    </div>

    <mat-dialog-content>
      @if (error()) {
        <p class="error-box" role="alert">{{ error() }}</p>
      }

      @if (pendingLink(); as link) {
        <div class="link-confirm-box">
          <div class="warning-badge">
            <mat-icon>verified_user</mat-icon>
            <span>Owner confirmation required</span>
          </div>
          <p>
            An existing JobPostingTracker account already exists for
            <strong>{{ link.email }}</strong>.
          </p>
          <p class="muted">
            To protect existing subscriptions and notification settings, Google sign-in will not be
            linked automatically. Confirm only if you own this existing account.
          </p>
          <div class="link-actions">
            <button
              mat-stroked-button
              type="button"
              [disabled]="busy()"
              (click)="cancelPendingLink()"
            >
              Cancel
            </button>
            <button
              mat-flat-button
              color="primary"
              type="button"
              [disabled]="busy()"
              (click)="confirmPendingLink()"
            >
              {{ busy() ? "Linking…" : "Confirm & Link Existing Account" }}
            </button>
          </div>
        </div>
      } @else {
        <p class="muted">
          Sign in with your Google account to follow companies, edit job preferences, and manage
          email alerts.
        </p>

        @if (!clientId) {
          <p class="error-box" role="alert">
            Google sign-in is not configured (set <code>window.__JPT_CONFIG__.googleClientId</code>).
          </p>
        } @else {
          @if (!gsiReady()) {
            <div class="loading-row" role="status">
              <mat-spinner diameter="22"></mat-spinner>
              <span>Loading Google Sign-In…</span>
            </div>
          }
          <div
            #gsiContainer
            class="gsi-host"
            [class.gsi-disabled]="busy()"
          ></div>
        }
      }
    </mat-dialog-content>
  `,
  styles: [
    `
      .dialog-header {
        display: flex;
        align-items: center;
        justify-content: space-between;
        padding-right: 12px;
      }
      .muted {
        color: var(--jpt-muted);
        font-size: 14px;
      }
      .error-box {
        padding: 10px 12px;
        border-radius: 8px;
        background: var(--jpt-danger-bg);
        color: var(--jpt-danger-ink);
        font-size: 13.5px;
      }
      .loading-row {
        display: flex;
        align-items: center;
        gap: 10px;
        margin: 12px 0;
        color: var(--jpt-muted);
      }
      .gsi-host {
        margin-top: 14px;
        min-height: 44px;
      }
      .gsi-disabled {
        pointer-events: none;
        opacity: 0.6;
      }
      .link-confirm-box {
        display: grid;
        gap: 10px;
      }
      .warning-badge {
        display: inline-flex;
        align-items: center;
        gap: 6px;
        width: fit-content;
        padding: 4px 10px;
        border-radius: 999px;
        background: #fff4e5;
        color: #8a4b00;
        font-size: 12.5px;
        font-weight: 600;
      }
      .link-actions {
        margin-top: 8px;
        display: flex;
        justify-content: flex-end;
        gap: 8px;
      }
    `,
  ],
})
export class SignInDialogComponent implements AfterViewInit, OnDestroy {
  @ViewChild("gsiContainer") gsiContainer?: ElementRef<HTMLDivElement>;

  readonly clientId: string;
  readonly gsiReady = signal(false);
  readonly busy = signal(false);
  readonly error = signal("");
  readonly pendingLink = signal<LinkConfirmationChallenge | null>(null);

  private challenge: AuthChallenge | null = null;
  private destroyed = false;

  constructor(
    private readonly api: ApiClientService,
    private readonly store: DashboardStore,
    private readonly zone: NgZone,
    @Optional() private readonly dialogRef?: MatDialogRef<SignInDialogComponent>,
    @Optional() @Inject(GOOGLE_CLIENT_ID) injectedClientId?: string,
  ) {
    this.clientId = (injectedClientId ?? runtimeConfig().googleClientId ?? "").trim();
  }

  ngAfterViewInit(): void {
    if (this.clientId) {
      void this.initGoogleButton();
    }
  }

  ngOnDestroy(): void {
    this.destroyed = true;
  }

  setChallengeForTest(challenge: AuthChallenge): void {
    this.challenge = challenge;
    this.gsiReady.set(true);
  }

  async initGoogleButton(): Promise<void> {
    try {
      const [, challenge] = await Promise.all([
        loadGoogleIdentityScript(),
        firstValueFrom(this.api.getAuthChallenge()),
      ]);
      if (this.destroyed) {
        return;
      }
      this.challenge = challenge;
      const gsi = window.google?.accounts?.id;
      const container = this.gsiContainer?.nativeElement;
      if (!gsi || !container) {
        this.error.set("Google Sign-In is unavailable in this browser.");
        return;
      }
      container.innerHTML = "";
      gsi.initialize({
        client_id: this.clientId,
        nonce: challenge.nonce,
        callback: (response) => {
          this.zone.run(() => {
            if (!response?.credential) {
              this.error.set("Google sign-in did not return a credential.");
              return;
            }
            void this.handleGoogleCredential(response.credential);
          });
        },
      });
      gsi.renderButton(container, {
        theme: "outline",
        size: "large",
        text: "continue_with",
        width: 340,
      });
      this.gsiReady.set(true);
    } catch (err) {
      if (!this.destroyed) {
        this.error.set(
          err instanceof Error ? err.message : "Could not initialize Google Sign-In.",
        );
      }
    }
  }

  async handleGoogleCredential(credential: string): Promise<void> {
    if (this.busy()) {
      return;
    }
    const csrfToken = this.challenge?.csrfToken;
    if (!csrfToken) {
      this.error.set("Sign-in challenge expired. Close and reopen Sign In.");
      return;
    }
    this.challenge = null;
    this.busy.set(true);
    this.error.set("");
    try {
      const result = await firstValueFrom(this.api.signInWithGoogle(credential, csrfToken));
      if (!result.authenticated) {
        throw new Error("Google sign-in failed.");
      }
      await this.store.reloadAfterLogin();
      this.dialogRef?.close(true);
    } catch (err) {
      if (err instanceof LinkConfirmationRequiredError) {
        this.pendingLink.set(err.challenge);
      } else {
        this.error.set(err instanceof Error ? err.message : "Google sign-in rejected.");
      }
    } finally {
      this.busy.set(false);
    }
  }

  async confirmPendingLink(): Promise<void> {
    const link = this.pendingLink();
    if (!link || this.busy()) {
      return;
    }
    this.busy.set(true);
    this.error.set("");
    try {
      const linked = await firstValueFrom(
        this.api.confirmAccountLink(link.linkToken, link.csrfToken),
      );
      if (!linked.authenticated) {
        throw new Error("Account linking failed.");
      }
      this.pendingLink.set(null);
      await this.store.reloadAfterLogin();
      this.dialogRef?.close(true);
    } catch (err) {
      this.pendingLink.set(null);
      this.error.set(
        err instanceof Error ? err.message : "Account linking confirmation failed.",
      );
    } finally {
      this.busy.set(false);
    }
  }

  async cancelPendingLink(): Promise<void> {
    const link = this.pendingLink();
    this.pendingLink.set(null);
    if (link) {
      await firstValueFrom(this.api.cancelAccountLink(link.csrfToken)).catch(() => undefined);
    }
    this.dialogRef?.close(false);
  }

  close(): void {
    if (this.pendingLink()) {
      void this.cancelPendingLink();
      return;
    }
    this.dialogRef?.close(false);
  }
}

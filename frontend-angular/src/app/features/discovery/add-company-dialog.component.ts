import { CommonModule } from "@angular/common";
import { Component, Inject, OnDestroy, OnInit, Optional, signal } from "@angular/core";
import {
  AbstractControl,
  FormControl,
  FormGroup,
  ReactiveFormsModule,
  ValidationErrors,
  Validators,
} from "@angular/forms";
import { MatButtonModule } from "@angular/material/button";
import { MAT_DIALOG_DATA, MatDialogModule, MatDialogRef } from "@angular/material/dialog";
import { MatFormFieldModule } from "@angular/material/form-field";
import { MatIconModule } from "@angular/material/icon";
import { MatInputModule } from "@angular/material/input";
import { MatProgressSpinnerModule } from "@angular/material/progress-spinner";
import { MatTabsModule } from "@angular/material/tabs";
import { firstValueFrom, Subscription, timer } from "rxjs";
import { switchMap, takeWhile } from "rxjs/operators";

import { ApiClientService } from "../../core/api-client.service";
import { DashboardStore } from "../../core/dashboard.store";
import {
  Company,
  DiscoveryReview,
  DiscoveryStage,
  DiscoveryTask,
  isValidHttpUrl,
  SessionExpiredError,
} from "../../core/models";

export interface AddCompanyDialogData {
  initialName?: string;
  resumeTask?: DiscoveryTask;
}

function httpUrlValidator(control: AbstractControl<string>): ValidationErrors | null {
  const value = (control.value ?? "").trim();
  if (!value) {
    return null;
  }
  return isValidHttpUrl(value) ? null : { invalidCareerUrl: true };
}

@Component({
  selector: "jpt-add-company-dialog",
  standalone: true,
  imports: [
    CommonModule,
    ReactiveFormsModule,
    MatDialogModule,
    MatButtonModule,
    MatFormFieldModule,
    MatIconModule,
    MatInputModule,
    MatProgressSpinnerModule,
    MatTabsModule,
  ],
  template: `
    <div class="dialog-header">
      <h2 mat-dialog-title>Add New Company</h2>
      <button
        mat-icon-button
        type="button"
        aria-label="Close"
        [disabled]="busy()"
        (click)="closeDialog()"
      >
        <mat-icon>close</mat-icon>
      </button>
    </div>

    <mat-dialog-content>
      <mat-tab-group
        [selectedIndex]="mode() === 'manual' ? 1 : 0"
        (selectedIndexChange)="setMode($event === 1 ? 'manual' : 'ai')"
      >
        <mat-tab label="AI Discovery" [disabled]="busy()"></mat-tab>
        <mat-tab label="Manual Entry" [disabled]="busy()"></mat-tab>
      </mat-tab-group>

      @if (error()) {
        <p class="error-box" role="alert">{{ error() }}</p>
      }

      @if (review(); as rev) {
        <div class="review-box">
          <p class="review-prompt">
            @if (rev.existingId) {
              Already registered in the career-site catalog. Reuse this existing company?
            } @else {
              Is this the company career site you want to subscribe to?
            }
          </p>
          <h3>
            {{ rev.name }}
            @if (rev.location) {
              <span class="rev-loc">· {{ rev.location }}</span>
            }
          </h3>
          <a [href]="rev.url" target="_blank" rel="noreferrer">{{ rev.url }} ↗</a>
          <p class="stage-note">Verified · {{ stage() }}</p>

          <div class="review-actions">
            <button mat-stroked-button type="button" [disabled]="busy()" (click)="rejectAndEdit()">
              Reject &amp; Edit
            </button>
            <button mat-stroked-button type="button" [disabled]="busy()" (click)="retry()">
              Retry
            </button>
            <button
              mat-flat-button
              color="primary"
              type="button"
              [disabled]="busy()"
              (click)="confirm()"
            >
              {{ busy() ? "Saving…" : "Confirm & Subscribe" }}
            </button>
          </div>
        </div>
      } @else if (task() && stage() !== "Failed") {
        <div class="polling-box" role="status">
          <mat-spinner diameter="26"></mat-spinner>
          <span>{{ stage() || "Queued" }}…</span>
        </div>
      } @else {
        <form [formGroup]="form" (ngSubmit)="submit()" class="entry-form">
          <mat-form-field appearance="outline" class="full-width">
            <mat-label>Company name</mat-label>
            <input matInput formControlName="name" maxlength="100" required />
            @if (form.controls.name.invalid && form.controls.name.touched) {
              <mat-error>Enter a company name.</mat-error>
            }
          </mat-form-field>

          @if (mode() === "manual") {
            <mat-form-field appearance="outline" class="full-width">
              <mat-label>Career site URL</mat-label>
              <input
                matInput
                type="url"
                formControlName="url"
                placeholder="https://company.com/careers"
                required
              />
              @if (form.controls.url.invalid && form.controls.url.touched) {
                <mat-error>Enter a valid HTTP or HTTPS careers URL.</mat-error>
              }
            </mat-form-field>
          }

          <div class="submit-row">
            <button
              mat-flat-button
              color="primary"
              type="submit"
              [disabled]="busy() || form.invalid"
            >
              @if (busy()) {
                Submitting…
              } @else if (mode() === "manual") {
                Verify site
              } @else {
                Discover site
              }
            </button>
          </div>
        </form>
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
      .entry-form {
        margin-top: 16px;
        display: grid;
        gap: 12px;
      }
      .full-width {
        width: 100%;
      }
      .submit-row {
        display: flex;
        justify-content: flex-end;
      }
      .error-box {
        margin: 14px 0 4px;
        padding: 10px 12px;
        border-radius: 8px;
        background: var(--jpt-danger-bg);
        color: var(--jpt-danger-ink);
        font-size: 13.5px;
      }
      .polling-box {
        display: flex;
        align-items: center;
        gap: 12px;
        padding: 24px 0;
        color: var(--jpt-muted);
      }
      .review-box {
        margin-top: 16px;
      }
      .review-prompt {
        color: var(--jpt-muted);
        margin-bottom: 8px;
      }
      .review-box h3 {
        margin: 0 0 6px;
      }
      .rev-loc {
        font-weight: 400;
        color: var(--jpt-muted);
      }
      .stage-note {
        margin-top: 8px;
        font-size: 13px;
        color: var(--jpt-success-ink);
      }
      .review-actions {
        margin-top: 16px;
        display: flex;
        flex-wrap: wrap;
        gap: 8px;
        justify-content: flex-end;
      }
    `,
  ],
})
export class AddCompanyDialogComponent implements OnInit, OnDestroy {
  readonly mode = signal<"ai" | "manual">("ai");
  readonly task = signal<DiscoveryTask | null>(null);
  readonly review = signal<DiscoveryReview | null>(null);
  readonly stage = signal<DiscoveryStage | "Failed" | "">("");
  readonly error = signal("");
  readonly busy = signal(false);

  readonly form = new FormGroup({
    name: new FormControl("", {
      nonNullable: true,
      validators: [Validators.required, Validators.maxLength(100)],
    }),
    url: new FormControl("", { nonNullable: true }),
  });

  private pollSub: Subscription | null = null;
  private pollDeadlineMs = 0;

  constructor(
    private readonly api: ApiClientService,
    private readonly store: DashboardStore,
    @Optional() private readonly dialogRef?: MatDialogRef<AddCompanyDialogComponent>,
    @Optional() @Inject(MAT_DIALOG_DATA) private readonly data?: AddCompanyDialogData,
  ) {}

  ngOnInit(): void {
    const resume = this.data?.resumeTask;
    if (resume) {
      this.setMode(resume.url ? "manual" : "ai");
      this.form.patchValue({ name: resume.name, url: resume.url ?? "" });
      this.task.set(resume);
      this.startPolling(resume.id);
    } else if (this.data?.initialName) {
      this.form.controls.name.setValue(this.data.initialName);
    }
  }

  ngOnDestroy(): void {
    this.stopPolling();
  }

  setMode(nextMode: "ai" | "manual"): void {
    this.stopPolling();
    this.clearPendingStorage();
    this.mode.set(nextMode);
    this.task.set(null);
    this.review.set(null);
    this.stage.set("");
    this.error.set("");

    const urlControl = this.form.controls.url;
    if (nextMode === "manual") {
      urlControl.setValidators([Validators.required, httpUrlValidator]);
    } else {
      urlControl.clearValidators();
    }
    urlControl.updateValueAndValidity();
  }

  async submit(): Promise<void> {
    if (this.busy()) {
      return;
    }
    const trimmedName = this.form.controls.name.value.trim();
    const trimmedUrl = this.form.controls.url.value.trim();
    if (!trimmedName || (this.mode() === "manual" && !isValidHttpUrl(trimmedUrl))) {
      this.form.markAllAsTouched();
      this.error.set("Enter a company name and a valid HTTP or HTTPS careers URL.");
      return;
    }
    if (this.form.invalid) {
      this.form.markAllAsTouched();
      return;
    }

    this.busy.set(true);
    this.error.set("");
    try {
      const created = await firstValueFrom(
        this.api.submitDiscoveryTask(
          trimmedName,
          this.mode() === "manual" ? trimmedUrl : undefined,
        ),
      );
      this.savePendingStorage(created);
      this.stage.set("Queued");
      this.task.set(created);
      this.startPolling(created.id);
    } catch (err) {
      this.handleError(err);
    } finally {
      this.busy.set(false);
    }
  }

  async confirm(): Promise<void> {
    const activeTask = this.task();
    if (!activeTask || this.busy()) {
      return;
    }
    this.busy.set(true);
    this.error.set("");
    try {
      const row = await firstValueFrom(this.api.confirmDiscoveryTask(activeTask.id));
      this.clearPendingStorage();
      await this.store.syncSubscriptions().catch(() => undefined);
      const saved: Company = { id: row.id, name: row.name, url: row.career_url };
      this.store.addDiscoveredCompany(saved);
      this.dialogRef?.close(saved);
    } catch (err) {
      this.handleError(err);
    } finally {
      this.busy.set(false);
    }
  }

  rejectAndEdit(): void {
    this.stopPolling();
    this.clearPendingStorage();
    this.task.set(null);
    this.review.set(null);
    this.stage.set("");
    this.error.set("");
  }

  retry(): void {
    this.rejectAndEdit();
    void this.submit();
  }

  closeDialog(): void {
    this.rejectAndEdit();
    this.dialogRef?.close();
  }

  private startPolling(taskId: string): void {
    this.stopPolling();
    this.pollDeadlineMs = Date.now() + 25_000;
    this.pollSub = timer(0, 500)
      .pipe(
        switchMap(() => this.api.getDiscoveryTask(taskId)),
        takeWhile(
          (payload) =>
            payload.status !== "Awaiting confirmation" && payload.status !== "Completed",
          true,
        ),
      )
      .subscribe({
        next: (payload) => {
          this.stage.set(payload.status);
          if (payload.status === "Awaiting confirmation" || payload.status === "Completed") {
            const rev = payload.review;
            if (!rev?.name || !rev?.url) {
              this.error.set("Verification result is unavailable.");
              this.stage.set("Failed");
              this.clearPendingStorage();
              this.stopPolling();
              return;
            }
            this.review.set({
              name: rev.name,
              url: rev.url,
              location: rev.location ?? undefined,
              existingId: rev.existing_id ?? undefined,
            });
            this.stopPolling();
            return;
          }
          if (Date.now() > this.pollDeadlineMs) {
            this.error.set("Verification timed out. Retry or switch to Manual Entry.");
            this.stage.set("Failed");
            this.clearPendingStorage();
            this.stopPolling();
          }
        },
        error: (err: unknown) => {
          this.stopPolling();
          this.clearPendingStorage();
          this.stage.set("Failed");
          this.handleError(err);
        },
      });
  }

  private stopPolling(): void {
    this.pollSub?.unsubscribe();
    this.pollSub = null;
  }

  private storageKey(): string | null {
    const uid = this.store.user()?.id;
    return uid ? this.store.pendingStorageKey(uid) : null;
  }

  private savePendingStorage(task: DiscoveryTask): void {
    const key = this.storageKey();
    if (key) {
      try {
        sessionStorage.setItem(key, JSON.stringify(task));
      } catch {
        // Ignore storage quota errors
      }
    }
  }

  private clearPendingStorage(): void {
    const key = this.storageKey();
    if (key) {
      try {
        sessionStorage.removeItem(key);
      } catch {
        // Ignore storage errors
      }
    }
  }

  private handleError(err: unknown): void {
    if (err instanceof SessionExpiredError) {
      this.store.handleSessionExpired(err.message);
      this.dialogRef?.close();
      return;
    }
    this.error.set(err instanceof Error ? err.message : "Company discovery failed.");
  }
}

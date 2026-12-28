import { COMMA, ENTER } from "@angular/cdk/keycodes";
import { CommonModule } from "@angular/common";
import { Component, effect, inject, OnInit, signal } from "@angular/core";
import { FormControl, FormGroup, ReactiveFormsModule, Validators } from "@angular/forms";
import { MatButtonModule } from "@angular/material/button";
import { MatCardModule } from "@angular/material/card";
import { MatChipInputEvent, MatChipsModule } from "@angular/material/chips";
import { MatDividerModule } from "@angular/material/divider";
import { MatFormFieldModule } from "@angular/material/form-field";
import { MatIconModule } from "@angular/material/icon";
import { MatInputModule } from "@angular/material/input";
import { MatProgressSpinnerModule } from "@angular/material/progress-spinner";
import { MatSelectModule } from "@angular/material/select";
import { MatSlideToggleModule } from "@angular/material/slide-toggle";
import { MatSnackBar, MatSnackBarModule } from "@angular/material/snack-bar";
import { RouterLink } from "@angular/router";

import { DashboardStore } from "../../core/dashboard.store";
import { EMPLOYMENT_TYPE_OPTIONS, UserProfilePatch } from "../../core/models";

@Component({
  selector: "jpt-preferences",
  standalone: true,
  imports: [
    CommonModule,
    ReactiveFormsModule,
    RouterLink,
    MatButtonModule,
    MatCardModule,
    MatChipsModule,
    MatDividerModule,
    MatFormFieldModule,
    MatIconModule,
    MatInputModule,
    MatProgressSpinnerModule,
    MatSelectModule,
    MatSlideToggleModule,
    MatSnackBarModule,
  ],
  template: `
    <section class="prefs-page">
      <div class="prefs-header">
        <div>
          <h1>Job &amp; Notification Preferences</h1>
          <p>
            Choose which jobs appear in your emails. Save your changes when you're done.
          </p>
        </div>
        <a mat-stroked-button routerLink="/">
          <mat-icon>arrow_back</mat-icon>
          Back to Dashboard
        </a>
      </div>

      @if (loading()) {
        <div class="loading-box" role="status">
          <mat-spinner diameter="28"></mat-spinner>
          <span>Loading your preferences…</span>
        </div>
      } @else if (!ready()) {
        <p role="alert">Could not load your preferences. Your settings are unchanged.</p>
        <button mat-stroked-button (click)="load()">Try again</button>
      } @else {
        <form [formGroup]="form" (ngSubmit)="save()">
          <mat-card appearance="outlined" class="prefs-card">
            <div class="toggle-row">
              <div>
                <h2>Email Job Alerts</h2>
                <p>
                  Receive digest emails when companies you follow post matching roles. Turning this
                  off keeps all subscriptions, titles, locations, and employment types saved.
                </p>
              </div>
              <mat-slide-toggle
                color="primary"
                formControlName="notificationTurnedOn"
                aria-label="Enable email job alerts"
              >
                {{ form.controls.notificationTurnedOn.value ? "Enabled" : "Paused" }}
              </mat-slide-toggle>
            </div>

            <mat-divider></mat-divider>

            <div class="section-grid">
              <div class="field-group">
                <h3>Target Job Titles</h3>
                <p class="hint">Leave empty to match any job title.</p>
                <mat-form-field appearance="outline" class="full-width">
                  <mat-label>Add target job titles</mat-label>
                  <mat-chip-grid #titleGrid aria-label="Target job titles">
                    @for (title of targetTitles(); track title) {
                      <mat-chip-row (removed)="removeTitle(title)">
                        {{ title }}
                        <button matChipRemove type="button" [attr.aria-label]="'Remove ' + title">
                          <mat-icon>cancel</mat-icon>
                        </button>
                      </mat-chip-row>
                    }
                    <input
                      placeholder="e.g. Software Engineer, Backend…"
                      [matChipInputFor]="titleGrid"
                      [matChipInputSeparatorKeyCodes]="separatorKeys"
                      [matChipInputAddOnBlur]="true"
                      (matChipInputTokenEnd)="onAddTitleChip($event)"
                    />
                  </mat-chip-grid>
                </mat-form-field>
              </div>

              <div class="field-group">
                <h3>Target Locations</h3>
                <p class="hint">Leave empty to match jobs in any location.</p>
                <mat-form-field appearance="outline" class="full-width">
                  <mat-label>Add preferred locations</mat-label>
                  <mat-chip-grid #locationGrid aria-label="Target locations">
                    @for (loc of locations(); track loc) {
                      <mat-chip-row (removed)="removeLocation(loc)">
                        {{ loc }}
                        <button matChipRemove type="button" [attr.aria-label]="'Remove ' + loc">
                          <mat-icon>cancel</mat-icon>
                        </button>
                      </mat-chip-row>
                    }
                    <input
                      placeholder="e.g. Toronto, Remote, New York…"
                      [matChipInputFor]="locationGrid"
                      [matChipInputSeparatorKeyCodes]="separatorKeys"
                      [matChipInputAddOnBlur]="true"
                      (matChipInputTokenEnd)="onAddLocationChip($event)"
                    />
                  </mat-chip-grid>
                </mat-form-field>
              </div>
            </div>

            <div class="field-group">
              <h3>Target Employment Types</h3>
              <p class="hint">
                Select one or more types, or leave unselected for all types. Co-op and Intern are
                treated equivalently during digest matching.
              </p>
              <mat-chip-listbox multiple aria-label="Employment types">
                @for (option of employmentOptions; track option) {
                  <mat-chip-option
                    [selected]="employmentTypes().includes(option)"
                    (click)="toggleEmploymentType(option)"
                  >
                    {{ option }}
                  </mat-chip-option>
                }
              </mat-chip-listbox>
            </div>

            <mat-divider></mat-divider>

            <div class="profile-grid">
              <mat-form-field appearance="outline">
                <mat-label>Display name</mat-label>
                <input matInput formControlName="displayName" maxlength="200" />
              </mat-form-field>

              <mat-form-field appearance="outline">
                <mat-label>Timezone (IANA)</mat-label>
                <input matInput formControlName="timezone" placeholder="America/New_York" />
                @if (form.controls.timezone.invalid) {
                  <mat-error>Enter a valid timezone (e.g. America/New_York).</mat-error>
                }
              </mat-form-field>

              <mat-form-field appearance="outline">
                <mat-label>Digest hour (0–23)</mat-label>
                <input matInput type="number" formControlName="digestHour" min="0" max="23" />
                @if (form.controls.digestHour.invalid) {
                  <mat-error>Digest hour must be between 0 and 23.</mat-error>
                }
              </mat-form-field>

              <mat-form-field appearance="outline">
                <mat-label>New subscription policy</mat-label>
                <mat-select formControlName="newSubscriberPolicy">
                  <mat-option value="only_new">Only new postings</mat-option>
                  <mat-option value="include_existing">Include existing openings</mat-option>
                </mat-select>
              </mat-form-field>
            </div>

            @if (formError()) {
              <p class="error-text" role="alert">{{ formError() }}</p>
            }

            <div class="actions">
              <button
                mat-flat-button
                color="primary"
                type="submit"
                [disabled]="saving() || form.invalid"
              >
                <mat-icon>save</mat-icon>
                {{ saving() ? "Saving…" : "Save Preferences" }}
              </button>
            </div>
          </mat-card>
        </form>
      }
    </section>
  `,
  styles: [
    `
      .prefs-page {
        margin-top: 28px;
      }
      .prefs-header {
        display: flex;
        align-items: flex-start;
        justify-content: space-between;
        gap: 16px;
        margin-bottom: 20px;
        flex-wrap: wrap;
      }
      .prefs-header h1 {
        margin: 0 0 6px;
        font-size: 28px;
        letter-spacing: -0.8px;
      }
      .prefs-header p {
        margin: 0;
        color: var(--jpt-muted);
      }
      .loading-box {
        display: flex;
        align-items: center;
        gap: 12px;
        padding: 32px 0;
        color: var(--jpt-muted);
      }
      .prefs-card {
        padding: 24px;
        border-radius: 16px;
        display: grid;
        gap: 22px;
      }
      .toggle-row {
        display: flex;
        align-items: center;
        justify-content: space-between;
        gap: 20px;
        flex-wrap: wrap;
      }
      .toggle-row h2,
      .field-group h3 {
        margin: 0 0 4px;
        font-size: 17px;
      }
      .toggle-row p,
      .hint {
        margin: 0 0 10px;
        color: var(--jpt-muted);
        font-size: 13.5px;
      }
      .section-grid {
        display: grid;
        grid-template-columns: repeat(2, minmax(0, 1fr));
        gap: 18px;
      }
      .profile-grid {
        display: grid;
        grid-template-columns: repeat(2, minmax(0, 1fr));
        gap: 14px;
      }
      .full-width {
        width: 100%;
      }
      .error-text {
        color: var(--jpt-danger-ink);
        margin: 0;
      }
      .actions {
        display: flex;
        justify-content: flex-end;
      }
      @media (max-width: 780px) {
        .section-grid,
        .profile-grid {
          grid-template-columns: minmax(0, 1fr);
        }
      }
    `,
  ],
})
export class PreferencesComponent implements OnInit {
  private readonly store = inject(DashboardStore);
  private readonly snackBar = inject(MatSnackBar);

  readonly separatorKeys = [ENTER, COMMA] as const;
  readonly employmentOptions = EMPLOYMENT_TYPE_OPTIONS;

  readonly loading = signal(true);
  readonly ready = signal(false);
  readonly saving = signal(false);
  readonly formError = signal("");

  readonly targetTitles = signal<string[]>([]);
  readonly locations = signal<string[]>([]);
  readonly employmentTypes = signal<string[]>([]);

  readonly form = new FormGroup({
    displayName: new FormControl("", { nonNullable: true, validators: [Validators.maxLength(200)] }),
    timezone: new FormControl("America/New_York", {
      nonNullable: true,
      validators: [Validators.required, Validators.maxLength(64)],
    }),
    digestHour: new FormControl(10, {
      nonNullable: true,
      validators: [Validators.required, Validators.min(0), Validators.max(23)],
    }),
    newSubscriberPolicy: new FormControl<"only_new" | "include_existing">("only_new", {
      nonNullable: true,
      validators: [Validators.required],
    }),
    notificationTurnedOn: new FormControl(true, { nonNullable: true }),
  });

  constructor() {
    // Keep the form in sync with the account menu's quick toggle.
    effect(() => {
      const enabled = this.store.profile()?.notification_turned_on;
      if (enabled !== undefined && this.ready()) {
        this.form.controls.notificationTurnedOn.setValue(enabled);
      }
    });
  }

  ngOnInit(): void {
    void this.load();
  }

  async load(): Promise<void> {
    this.loading.set(true);
    const profile = await this.store.loadProfile(true);
    if (profile) {
      this.form.patchValue({
        displayName: profile.display_name ?? "",
        timezone: profile.timezone || "America/New_York",
        digestHour: profile.digest_hour ?? 10,
        newSubscriberPolicy: profile.new_subscriber_policy ?? "only_new",
        notificationTurnedOn: profile.notification_turned_on,
      });
      this.targetTitles.set([...(profile.target_titles ?? [])]);
      this.locations.set([...(profile.locations ?? [])]);
      this.employmentTypes.set([...(profile.target_employment_type ?? [])]);
    }
    this.ready.set(!!profile);
    this.loading.set(false);
  }

  onAddTitleChip(event: MatChipInputEvent): void {
    this.addTitle(event.value);
    event.chipInput.clear();
  }

  addTitle(raw: string): void {
    const cleaned = raw.trim();
    if (!cleaned) {
      return;
    }
    this.targetTitles.update((list) =>
      list.some((item) => item.toLowerCase() === cleaned.toLowerCase()) ? list : [...list, cleaned],
    );
  }

  removeTitle(title: string): void {
    this.targetTitles.update((list) => list.filter((item) => item !== title));
  }

  onAddLocationChip(event: MatChipInputEvent): void {
    this.addLocation(event.value);
    event.chipInput.clear();
  }

  addLocation(raw: string): void {
    const cleaned = raw.trim();
    if (!cleaned) {
      return;
    }
    this.locations.update((list) =>
      list.some((item) => item.toLowerCase() === cleaned.toLowerCase()) ? list : [...list, cleaned],
    );
  }

  removeLocation(loc: string): void {
    this.locations.update((list) => list.filter((item) => item !== loc));
  }

  toggleEmploymentType(option: string): void {
    this.employmentTypes.update((list) =>
      list.includes(option) ? list.filter((item) => item !== option) : [...list, option],
    );
  }

  async save(): Promise<void> {
    if (!this.ready() || this.form.invalid || this.saving()) {
      this.form.markAllAsTouched();
      return;
    }
    this.saving.set(true);
    this.formError.set("");

    const raw = this.form.getRawValue();
    const patch: UserProfilePatch = {
      display_name: raw.displayName.trim() || null,
      timezone: raw.timezone.trim(),
      digest_hour: Number(raw.digestHour),
      new_subscriber_policy: raw.newSubscriberPolicy,
      target_titles: this.targetTitles(),
      locations: this.locations(),
      target_employment_type: this.employmentTypes(),
      notification_turned_on: raw.notificationTurnedOn,
    };

    try {
      await this.store.savePreferences(patch);
      this.snackBar.open("Preferences saved.", "Dismiss", { duration: 3000 });
    } catch (err) {
      this.formError.set(err instanceof Error ? err.message : "Could not save preferences.");
    } finally {
      this.saving.set(false);
    }
  }
}

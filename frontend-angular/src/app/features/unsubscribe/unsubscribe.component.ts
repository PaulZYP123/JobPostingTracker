import { CommonModule } from "@angular/common";
import { Component, inject, OnInit, signal } from "@angular/core";
import { MatButtonModule } from "@angular/material/button";
import { MatCardModule } from "@angular/material/card";
import { MatIconModule } from "@angular/material/icon";
import { ActivatedRoute, RouterLink } from "@angular/router";

@Component({
  selector: "jpt-unsubscribe",
  standalone: true,
  imports: [CommonModule, RouterLink, MatButtonModule, MatCardModule, MatIconModule],
  template: `
    <section class="unsub-page">
      <mat-card appearance="outlined" class="unsub-card">
        <div class="badge">
          <mat-icon>mark_email_read</mat-icon>
          <span>No sign-in required</span>
        </div>
        <h1>Manage Email Alert Unsubscribe</h1>
        @if (signedEndpoint()) {
          <p>
            You opened a signed unsubscribe link. Continue to the confirmation form to turn off
            all job alerts while keeping your saved subscriptions intact.
          </p>
          <div class="actions">
            <a mat-flat-button color="primary" [href]="signedEndpoint()">
              Continue to Unsubscribe Confirmation
            </a>
            <a mat-stroked-button routerLink="/">Return to Dashboard</a>
          </div>
        } @else {
          <p>
            Signed unsubscribe links from digest emails open directly at
            <code>/api/v1/unsubscribe</code> without requiring a dashboard session. You can also
            manage alert settings anytime from Preferences.
          </p>
          <div class="actions">
            <a mat-flat-button color="primary" routerLink="/preferences">Open Preferences</a>
            <a mat-stroked-button routerLink="/">Return to Dashboard</a>
          </div>
        }
      </mat-card>
    </section>
  `,
  styles: [
    `
      .unsub-page {
        margin-top: 36px;
        display: flex;
        justify-content: center;
      }
      .unsub-card {
        max-width: 560px;
        padding: 28px;
        border-radius: 16px;
      }
      .badge {
        display: inline-flex;
        align-items: center;
        gap: 6px;
        padding: 4px 10px;
        border-radius: 999px;
        background: var(--jpt-primary-soft);
        color: var(--jpt-primary);
        font-size: 12.5px;
        font-weight: 600;
        margin-bottom: 12px;
      }
      .unsub-card h1 {
        margin: 0 0 10px;
        font-size: 24px;
      }
      .unsub-card p {
        color: var(--jpt-muted);
      }
      .actions {
        margin-top: 18px;
        display: flex;
        flex-wrap: wrap;
        gap: 10px;
      }
    `,
  ],
})
export class UnsubscribeComponent implements OnInit {
  private readonly route = inject(ActivatedRoute);
  readonly signedEndpoint = signal<string | null>(null);

  ngOnInit(): void {
    const token = this.route.snapshot.queryParamMap.get("token")?.trim();
    if (token) {
      this.signedEndpoint.set(`/api/v1/unsubscribe?token=${encodeURIComponent(token)}`);
    }
  }
}

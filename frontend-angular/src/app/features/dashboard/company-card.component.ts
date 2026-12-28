import { CommonModule } from "@angular/common";
import { Component, EventEmitter, Input, Output } from "@angular/core";
import { MatButtonModule } from "@angular/material/button";
import { MatCardModule } from "@angular/material/card";
import { MatIconModule } from "@angular/material/icon";
import { MatProgressSpinnerModule } from "@angular/material/progress-spinner";

import { Company, companyAvatarColor, isValidHttpUrl } from "../../core/models";

@Component({
  selector: "jpt-company-card",
  standalone: true,
  imports: [CommonModule, MatCardModule, MatButtonModule, MatIconModule, MatProgressSpinnerModule],
  template: `
    <mat-card class="company-card" appearance="outlined">
      <div class="card-body">
        <span
          class="company-avatar"
          aria-hidden="true"
          [style.background]="avatarColor"
        >
          {{ company.name.slice(0, 1).toUpperCase() }}
        </span>

        <div class="company-meta">
          <strong class="company-name" [title]="company.name">{{ company.name }}</strong>
          @if (validUrl) {
            <a
              class="company-url"
              [href]="company.url"
              [title]="company.url"
              target="_blank"
              rel="noreferrer"
            >
              <span>{{ hostLabel }}</span>
              <mat-icon class="external-icon">open_in_new</mat-icon>
            </a>
          }
        </div>

        <button
          mat-stroked-button
          type="button"
          class="action-btn"
          [class.subscribed-btn]="subscribed"
          [class.subscribe-btn]="!subscribed"
          [disabled]="busy"
          [attr.aria-label]="(subscribed ? 'Unsubscribe from ' : 'Subscribe to ') + company.name"
          (click)="toggle.emit(company)"
        >
          @if (!saving) {
            <mat-icon [class.state-default]="subscribed">{{ subscribed ? "check" : "add" }}</mat-icon>
          }
          @if (saving) {
            <mat-spinner diameter="16"></mat-spinner>
          } @else if (subscribed) {
            <span class="state-default">Subscribed</span>
            <span class="state-hover">Unsubscribe</span>
          } @else {
            <span>Subscribe</span>
          }
        </button>
      </div>
    </mat-card>
  `,
  styles: [
    `
      .company-card {
        border-radius: 14px;
        border-color: var(--jpt-border);
        background: var(--jpt-surface);
      }
      .card-body {
        display: flex;
        align-items: center;
        gap: 12px;
        padding: 16px;
      }
      .company-avatar {
        flex: none;
        width: 44px;
        height: 44px;
        border-radius: 11px;
        display: grid;
        place-items: center;
        color: #ffffff;
        font-size: 20px;
        font-weight: 700;
      }
      .company-meta {
        flex: 1;
        min-width: 0;
      }
      .company-name {
        display: block;
        font-size: 16px;
        font-weight: 600;
        white-space: nowrap;
        overflow: hidden;
        text-overflow: ellipsis;
      }
      .company-url {
        display: inline-flex;
        align-items: center;
        gap: 3px;
        max-width: 100%;
        color: var(--jpt-muted);
        text-decoration: none;
        font-size: 12.5px;
        margin-top: 2px;
      }
      .company-url:hover {
        text-decoration: underline;
        color: var(--jpt-primary);
      }
      .external-icon {
        font-size: 14px;
        width: 14px;
        height: 14px;
      }
      .action-btn {
        flex: none;
        min-width: 114px;
        border-radius: 9px !important;
      }
      .subscribe-btn {
        color: var(--jpt-primary) !important;
        background: #edf4ff !important;
        border-color: transparent !important;
      }
      .subscribed-btn {
        color: var(--jpt-success-ink) !important;
        background: var(--jpt-success-bg) !important;
        border-color: transparent !important;
      }
      .subscribed-btn .state-hover {
        display: none;
      }
      .subscribed-btn:hover,
      .subscribed-btn:focus-visible {
        color: var(--jpt-danger-ink) !important;
        background: var(--jpt-danger-bg) !important;
      }
      .subscribed-btn:hover .state-default,
      .subscribed-btn:focus-visible .state-default {
        display: none;
      }
      .subscribed-btn:hover .state-hover,
      .subscribed-btn:focus-visible .state-hover {
        display: inline;
      }
    `,
  ],
})
export class CompanyCardComponent {
  @Input({ required: true }) company!: Company;
  @Input() subscribed = false;
  @Input() busy = false;
  @Input() saving = false;
  @Output() toggle = new EventEmitter<Company>();

  get avatarColor(): string {
    return companyAvatarColor(this.company.id);
  }

  get validUrl(): boolean {
    return isValidHttpUrl(this.company.url);
  }

  get hostLabel(): string {
    try {
      return new URL(this.company.url).hostname;
    } catch {
      return this.company.url;
    }
  }
}

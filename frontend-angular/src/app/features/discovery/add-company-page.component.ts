import { Component, inject, OnInit } from "@angular/core";
import { MatButtonModule } from "@angular/material/button";
import { MatCardModule } from "@angular/material/card";
import { MatDialog, MatDialogModule } from "@angular/material/dialog";
import { MatIconModule } from "@angular/material/icon";
import { MatSnackBar, MatSnackBarModule } from "@angular/material/snack-bar";
import { Router, RouterLink } from "@angular/router";

import { Company } from "../../core/models";
import { AddCompanyDialogComponent } from "./add-company-dialog.component";

@Component({
  selector: "jpt-add-company-page",
  standalone: true,
  imports: [RouterLink, MatButtonModule, MatCardModule, MatDialogModule, MatIconModule, MatSnackBarModule],
  template: `
    <section class="add-page">
      <mat-card appearance="outlined" class="add-card">
        <h1>Add a New Company</h1>
        <p>
          Discover a company's career site automatically or supply its careers URL manually for
          verification before subscribing.
        </p>
        <div class="actions">
          <button mat-flat-button color="primary" type="button" (click)="openModal()">
            <mat-icon>add_business</mat-icon>
            Open Company Discovery
          </button>
          <a mat-stroked-button routerLink="/">Back to Dashboard</a>
        </div>
      </mat-card>
    </section>
  `,
  styles: [
    `
      .add-page {
        margin-top: 32px;
      }
      .add-card {
        max-width: 560px;
        padding: 24px;
        border-radius: 16px;
      }
      .add-card h1 {
        margin: 0 0 8px;
      }
      .add-card p {
        color: var(--jpt-muted);
      }
      .actions {
        margin-top: 16px;
        display: flex;
        gap: 10px;
      }
    `,
  ],
})
export class AddCompanyPageComponent implements OnInit {
  private readonly dialog = inject(MatDialog);
  private readonly router = inject(Router);
  private readonly snackBar = inject(MatSnackBar);

  ngOnInit(): void {
    this.openModal();
  }

  openModal(): void {
    const ref = this.dialog.open(AddCompanyDialogComponent, {
      width: "520px",
      maxWidth: "95vw",
      data: {},
    });
    ref.afterClosed().subscribe((created?: Company) => {
      if (created) {
        this.snackBar.open(`Subscribed to ${created.name}`, "Dismiss", { duration: 3000 });
        void this.router.navigateByUrl("/");
      }
    });
  }
}

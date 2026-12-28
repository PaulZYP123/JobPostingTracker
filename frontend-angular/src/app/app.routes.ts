import { Routes } from "@angular/router";

import { authGuard } from "./core/auth.guard";
import { DashboardComponent } from "./features/dashboard/dashboard.component";

export const appRoutes: Routes = [
  { path: "", component: DashboardComponent, data: { section: "all" } },
  { path: "subscriptions", component: DashboardComponent, data: { section: "subscriptions" } },
  { path: "discover", component: DashboardComponent, data: { section: "discover" } },
  {
    path: "preferences",
    canActivate: [authGuard],
    loadComponent: () =>
      import("./features/preferences/preferences.component").then((m) => m.PreferencesComponent),
  },
  {
    path: "add",
    canActivate: [authGuard],
    loadComponent: () =>
      import("./features/discovery/add-company-page.component").then(
        (m) => m.AddCompanyPageComponent,
      ),
  },
  {
    path: "unsubscribe",
    loadComponent: () =>
      import("./features/unsubscribe/unsubscribe.component").then((m) => m.UnsubscribeComponent),
  },
  { path: "**", redirectTo: "" },
];

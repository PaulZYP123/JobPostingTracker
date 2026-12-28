import { inject } from "@angular/core";
import { CanActivateFn, Router } from "@angular/router";
import { catchError, map, of } from "rxjs";

import { DashboardStore } from "./dashboard.store";

/**
 * Shares the single GET /api/v1/auth/session lookup with DashboardStore.bootstrap()
 * so deep-linking into /preferences or /add never duplicates session requests.
 */
export const authGuard: CanActivateFn = () => {
  const store = inject(DashboardStore);
  const router = inject(Router);

  return store.ensureSession().pipe(
    map((account) => {
      if (account) {
        return true;
      }
      store.promptSignIn();
      return router.createUrlTree(["/"]);
    }),
    catchError(() => {
      store.promptSignIn();
      return of(router.createUrlTree(["/"]));
    }),
  );
};

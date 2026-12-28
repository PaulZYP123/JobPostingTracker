import { computed, Injectable, signal } from "@angular/core";
import { firstValueFrom, Observable, of } from "rxjs";
import { catchError, map, shareReplay, switchMap, tap } from "rxjs/operators";

import { ApiClientService } from "./api-client.service";
import {
  Company,
  DiscoveryTask,
  SessionExpiredError,
  SessionUser,
  SubscriptionRow,
  UserProfile,
  UserProfilePatch,
} from "./models";

function toSessionUser(payload: {
  authenticated: boolean;
  user_id: string | null;
  email: string | null;
  is_staff?: boolean;
}): SessionUser | null {
  if (!payload?.authenticated || !payload.user_id || !payload.email) {
    return null;
  }
  return {
    id: payload.user_id,
    email: payload.email,
    name: payload.email.split("@")[0],
    isStaff: Boolean(payload.is_staff),
  };
}

function toCompanyFromSubscription(row: SubscriptionRow): Company {
  return {
    id: row.company_id,
    name: row.company_name || row.company_id,
    url: row.career_url || "",
  };
}

function markPerf(name: string): void {
  if (typeof performance !== "undefined" && typeof performance.mark === "function") {
    try {
      performance.mark(name);
    } catch {
      // Ignore performance API errors in restricted test sandboxes
    }
  }
}

@Injectable({ providedIn: "root" })
export class DashboardStore {
  private readonly _user = signal<SessionUser | null>(null);
  private readonly _sessionReady = signal(false);
  private readonly _listsLoading = signal(false);
  private readonly _catalog = signal<Company[]>([]);
  private readonly _subscriptions = signal<Company[]>([]);
  private readonly _profile = signal<UserProfile | null>(null);
  private readonly _busyKey = signal("");
  private readonly _error = signal("");
  private readonly _signInPrompted = signal(false);
  private readonly _pendingResumeTask = signal<DiscoveryTask | null>(null);

  /** Maps company_id -> subscription record id for server-verified DELETEs. */
  private readonly subscriptionIdByCompany = new Map<string, string>();
  /** Shared in-flight/resolved session lookup so route guards and components share ONE /auth/session call. */
  private sharedSession$: Observable<SessionUser | null> | null = null;
  private activeBootstrap: Promise<void> | null = null;

  readonly user = this._user.asReadonly();
  readonly sessionReady = this._sessionReady.asReadonly();
  readonly listsLoading = this._listsLoading.asReadonly();
  readonly subscriptions = this._subscriptions.asReadonly();
  readonly profile = this._profile.asReadonly();
  readonly busyKey = this._busyKey.asReadonly();
  readonly error = this._error.asReadonly();
  readonly signInPrompted = this._signInPrompted.asReadonly();
  readonly pendingResumeTask = this._pendingResumeTask.asReadonly();

  /**
   * Preserves V5 issue 7 fix (docs/V6/LaggingSolution.md):
   * Never flash subscribed companies while subscriptions are still loading; once both lists
   * arrive (in either order), filter out subscribed company IDs deterministically.
   */
  readonly discoverCompanies = computed<Company[]>(() => {
    if (this._listsLoading()) {
      return [];
    }
    const subscribedIds = new Set(this._subscriptions().map((c) => c.id));
    return this._catalog().filter((company) => !subscribedIds.has(company.id));
  });

  readonly subscribedIds = computed<Set<string>>(
    () => new Set(this._subscriptions().map((c) => c.id)),
  );

  constructor(private readonly api: ApiClientService) {}

  pendingStorageKey(userId: string): string {
    return `jpt.task.angular.${userId}`;
  }

  /**
   * Shared single session lookup for both route guards and dashboard bootstrap.
   */
  ensureSession(): Observable<SessionUser | null> {
    if (!this.sharedSession$) {
      this.sharedSession$ = this.api.getSession().pipe(
        map((payload) => toSessionUser(payload)),
        tap((account) => {
          this._user.set(account);
          this._sessionReady.set(true);
          markPerf("jpt:session-ready");
        }),
        shareReplay({ bufferSize: 1, refCount: false }),
      );
    }
    return this.sharedSession$;
  }

  /**
   * Parallel startup (docs/V6/LaggingSolution.md):
   * 1) Start ONE GET /api/v1/auth/session alongside GET /api/v1/companies?active_only=true.
   * 2) Render user info immediately once /auth/session resolves.
   * 3) Load /subscriptions ONLY after authentication (skip completely on signed-out visits).
   * 4) Filter Discover list once BOTH lists arrive regardless of completion order.
   */
  bootstrap(forceRefresh = false): Promise<void> {
    if (this.activeBootstrap && !forceRefresh) {
      return this.activeBootstrap;
    }
    if (forceRefresh) {
      this.sharedSession$ = null;
    }

    markPerf("jpt:bootstrap-start");
    this._listsLoading.set(true);
    this._error.set("");

    const run = (async () => {
      const session$ = this.ensureSession();
      const companiesPromise = firstValueFrom(this.api.getCompanies());

      const accountAndSubscriptionsPromise = firstValueFrom(
        session$.pipe(
          switchMap((account) => {
            if (!account) {
              this.subscriptionIdByCompany.clear();
              this._subscriptions.set([]);
              this._profile.set(null);
              return of<Company[]>([]);
            }
            return this.api
              .getSubscriptions(account.id)
              .pipe(map((rows) => this.applySubscriptions(rows)));
          }),
        ),
      );

      const [subsResult, companiesResult] = await Promise.allSettled([
        accountAndSubscriptionsPromise,
        companiesPromise,
      ]);

      if (subsResult.status === "rejected") {
        this._listsLoading.set(false);
        this.handleLoadError(subsResult.reason);
        return;
      }
      if (companiesResult.status === "rejected") {
        this._listsLoading.set(false);
        this.handleLoadError(companiesResult.reason);
        return;
      }

      this._catalog.set(companiesResult.value);
      this._listsLoading.set(false);
      markPerf("jpt:dashboard-usable");

      const current = this._user();
      if (current) {
        this.restorePendingDiscovery(current.id);
      }
    })();

    this.activeBootstrap = run.finally(() => {
      this.activeBootstrap = null;
    });
    return this.activeBootstrap;
  }

  async reloadAfterLogin(): Promise<void> {
    this._signInPrompted.set(false);
    await this.bootstrap(true);
  }

  async refreshDiscover(): Promise<void> {
    this._busyKey.set("refresh");
    this._error.set("");
    try {
      const companies = await firstValueFrom(this.api.getCompanies());
      this._catalog.set(companies);
    } catch (err) {
      this.handleMutationError(err);
    } finally {
      this._busyKey.set("");
    }
  }

  isSubscribed(companyId: string): boolean {
    return this.subscribedIds().has(companyId);
  }

  async subscribe(company: Company): Promise<Company> {
    const account = this._user();
    if (!account) {
      this.promptSignIn();
      throw new SessionExpiredError("Sign in to follow companies.");
    }
    this._busyKey.set(company.id);
    this._error.set("");
    try {
      const row = await firstValueFrom(this.api.createSubscription(account.id, company.id));
      this.subscriptionIdByCompany.set(company.id, row.id);
      const saved = toCompanyFromSubscription(row);
      this._subscriptions.update((list) => [saved, ...list.filter((c) => c.id !== saved.id)]);
      return saved;
    } catch (err) {
      this.handleMutationError(err);
      throw err;
    } finally {
      this._busyKey.set("");
    }
  }

  async unsubscribe(company: Company): Promise<void> {
    const account = this._user();
    if (!account) {
      this.promptSignIn();
      throw new SessionExpiredError("Sign in to manage subscriptions.");
    }
    const subId = this.subscriptionIdByCompany.get(company.id);
    if (!subId) {
      throw new Error("Subscription record missing. Reload to sync.");
    }
    this._busyKey.set(company.id);
    this._error.set("");
    try {
      await firstValueFrom(this.api.deleteSubscription(subId));
      this.subscriptionIdByCompany.delete(company.id);
      this._subscriptions.update((list) => list.filter((c) => c.id !== company.id));
      this._catalog.update((list) =>
        list.some((c) => c.id === company.id) ? list : [company, ...list],
      );
    } catch (err) {
      this.handleMutationError(err);
      throw err;
    } finally {
      this._busyKey.set("");
    }
  }

  async syncSubscriptions(): Promise<Company[]> {
    const account = this._user();
    if (!account) {
      return [];
    }
    const rows = await firstValueFrom(this.api.getSubscriptions(account.id));
    return this.applySubscriptions(rows);
  }

  addDiscoveredCompany(company: Company): void {
    this._subscriptions.update((list) => [company, ...list.filter((c) => c.id !== company.id)]);
    this._catalog.update((list) =>
      list.some((c) => c.id === company.id) ? list : [company, ...list],
    );
    this._pendingResumeTask.set(null);
  }

  async loadProfile(force = false): Promise<UserProfile | null> {
    const account = this._user();
    if (!account) {
      return null;
    }
    if (!force && this._profile()?.id === account.id) {
      return this._profile();
    }
    this._error.set("");
    try {
      const prof = await firstValueFrom(this.api.getUserProfile(account.id));
      this._profile.set(prof);
      return prof;
    } catch (err) {
      this.handleMutationError(err);
      return null;
    }
  }

  async savePreferences(patch: UserProfilePatch): Promise<UserProfile> {
    const account = this._user();
    if (!account) {
      this.promptSignIn();
      throw new SessionExpiredError("Sign in to edit preferences.");
    }
    this._busyKey.set("preferences");
    this._error.set("");
    try {
      const updated = await firstValueFrom(this.api.updateUserProfile(account.id, patch));
      this._profile.set(updated);
      return updated;
    } catch (err) {
      this.handleMutationError(err);
      throw err;
    } finally {
      this._busyKey.set("");
    }
  }

  async toggleNotifications(enabled: boolean): Promise<boolean> {
    const updated = await this.savePreferences({ notification_turned_on: enabled });
    return updated.notification_turned_on;
  }

  async signOut(): Promise<void> {
    this._busyKey.set("logout");
    this._error.set("");
    try {
      await firstValueFrom(this.api.logout());
      this.resetAuthenticatedState();
      this.sharedSession$ = of(null);
      const publicCatalog = await firstValueFrom(
        this.api.getCompanies().pipe(catchError(() => of(this._catalog()))),
      );
      this._catalog.set(publicCatalog);
    } catch (err) {
      this.handleMutationError(err);
      throw err;
    } finally {
      this._busyKey.set("");
    }
  }

  handleSessionExpired(message = "Your session expired. Please sign in again."): void {
    this.resetAuthenticatedState();
    this.sharedSession$ = null;
    this._error.set(message);
    this._signInPrompted.set(true);
  }

  promptSignIn(): void {
    this._signInPrompted.set(true);
  }

  clearSignInPrompt(): void {
    this._signInPrompted.set(false);
  }

  clearPendingResumeTask(): void {
    this._pendingResumeTask.set(null);
  }

  private applySubscriptions(rows: SubscriptionRow[]): Company[] {
    this.subscriptionIdByCompany.clear();
    for (const row of rows) {
      this.subscriptionIdByCompany.set(row.company_id, row.id);
    }
    const companies = rows.map(toCompanyFromSubscription);
    this._subscriptions.set(companies);
    return companies;
  }

  private restorePendingDiscovery(userId: string): void {
    try {
      const raw = sessionStorage.getItem(this.pendingStorageKey(userId));
      if (!raw) {
        return;
      }
      const parsed = JSON.parse(raw) as DiscoveryTask;
      if (parsed?.id && parsed?.name) {
        this._pendingResumeTask.set(parsed);
      }
    } catch {
      // Ignore corrupt storage values
    }
  }

  private resetAuthenticatedState(): void {
    this._user.set(null);
    this._subscriptions.set([]);
    this._profile.set(null);
    this._pendingResumeTask.set(null);
    this.subscriptionIdByCompany.clear();
  }

  private handleLoadError(err: unknown): void {
    if (err instanceof SessionExpiredError) {
      this.handleSessionExpired(err.message);
      return;
    }
    this._error.set(err instanceof Error ? err.message : "Could not load dashboard data.");
  }

  private handleMutationError(err: unknown): void {
    if (err instanceof SessionExpiredError) {
      this.handleSessionExpired(err.message);
      return;
    }
    this._error.set(err instanceof Error ? err.message : "Operation failed. Please retry.");
  }
}

import {
  HttpClient,
  HttpErrorResponse,
  HttpHeaders,
  HttpParams,
} from "@angular/common/http";
import { Inject, Injectable, InjectionToken, Optional } from "@angular/core";
import { Observable, of, throwError, timer } from "rxjs";
import { catchError, map, mergeMap, retry, switchMap } from "rxjs/operators";

import {
  ApiErrorBody,
  AuthChallenge,
  AuthSessionPayload,
  Company,
  CompanyRow,
  DiscoveryTask,
  DiscoveryTaskPayload,
  isValidHttpUrl,
  LinkConfirmationRequiredError,
  runtimeConfig,
  SessionExpiredError,
  SubscriptionRow,
  UserProfile,
  UserProfilePatch,
} from "./models";

export const API_BASE_URL = new InjectionToken<string>("JPT_API_BASE_URL");
export const GOOGLE_CLIENT_ID = new InjectionToken<string>("JPT_GOOGLE_CLIENT_ID");

const RETRYABLE_STATUSES = new Set([500, 503, 504]);
const MAX_WRITE_RETRIES = 2;

function newIdempotencyKey(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  return (
    "idem-" +
    Date.now().toString(36) +
    "-" +
    Math.random().toString(36).slice(2, 12)
  );
}

@Injectable({ providedIn: "root" })
export class ApiClientService {
  private readonly baseUrl: string;

  constructor(
    private readonly http: HttpClient,
    @Optional() @Inject(API_BASE_URL) injectedBase?: string,
  ) {
    const raw = (injectedBase ?? runtimeConfig().apiBaseUrl ?? "/api/v1").trim();
    this.baseUrl = raw.replace(/\/$/, "");
  }

  private resolveSameOriginUrl(path: string): string {
    const target = `${this.baseUrl}${path}`;
    const origin =
      typeof window !== "undefined" && window.location?.origin
        ? window.location.origin
        : "https://localhost";
    const resolved = new URL(target, origin);
    if (resolved.origin !== origin) {
      throw new Error("Same-origin API required.");
    }
    return `${resolved.pathname}${resolved.search}`;
  }

  private isRetryableWriteError(err: unknown): { retryable: boolean; delayMs: number } {
    if (!(err instanceof HttpErrorResponse)) {
      return { retryable: false, delayMs: 0 };
    }
    const payload = (err.error && typeof err.error === "object" ? err.error : {}) as ApiErrorBody;
    const retryHeader = err.headers?.get("X-Retryable") === "true";
    const retryable =
      RETRYABLE_STATUSES.has(err.status) ||
      (err.status === 409 && payload.error_code === "idempotency_in_progress") ||
      (retryHeader && err.status !== 403 && err.status !== 422);
    if (!retryable) {
      return { retryable: false, delayMs: 0 };
    }
    const rawRetryAfter = err.headers?.get("Retry-After");
    const parsedSec = rawRetryAfter !== null && rawRetryAfter !== undefined ? Number(rawRetryAfter) : 0.25;
    const delayMs = Number.isFinite(parsedSec)
      ? Math.min(2000, Math.max(0, parsedSec * 1000))
      : 250;
    return { retryable: true, delayMs };
  }

  private translateError(err: unknown): Observable<never> {
    if (err instanceof SessionExpiredError || err instanceof LinkConfirmationRequiredError) {
      return throwError(() => err);
    }
    if (err instanceof HttpErrorResponse) {
      const payload = (err.error && typeof err.error === "object" ? err.error : {}) as ApiErrorBody;
      if (err.status === 401) {
        return throwError(() => new SessionExpiredError("Your session expired. Please sign in again."));
      }
      if (
        err.status === 409 &&
        payload.link_confirmation_required === true &&
        payload.link_token &&
        payload.csrf_token &&
        payload.email
      ) {
        return throwError(
          () =>
            new LinkConfirmationRequiredError({
              email: payload.email!,
              linkToken: payload.link_token!,
              csrfToken: payload.csrf_token!,
              detail:
                payload.detail ||
                "An existing account with this email already exists. Confirm ownership to link.",
            }),
        );
      }
      if (err.status === 409) {
        if (payload.error_code === "idempotency_conflict") {
          return throwError(() => new Error("Conflicting request. Please reload and try again."));
        }
        return throwError(
          () => new Error(payload.detail || "Record already exists. Reload to sync."),
        );
      }
      if (err.status === 403 && payload.error_code === "csrf_failed") {
        return throwError(() => new Error("Security check failed (CSRF). Please retry."));
      }
      return throwError(
        () => new Error(payload.detail || `Request failed (${err.status}). Please retry.`),
      );
    }
    return throwError(() => (err instanceof Error ? err : new Error("Unexpected network error.")));
  }

  private getJson<T>(path: string, params?: HttpParams): Observable<T> {
    let url: string;
    try {
      url = this.resolveSameOriginUrl(path);
    } catch (e) {
      return throwError(() => e);
    }
    return this.http
      .get<T>(url, {
        params,
        withCredentials: true,
        headers: new HttpHeaders({ "Cache-Control": "no-store" }),
      })
      .pipe(catchError((err) => this.translateError(err)));
  }

  private fetchCsrfToken(): Observable<string> {
    return this.getJson<{ csrf_token: string; nonce?: string }>("/auth/csrf").pipe(
      map((res) => {
        if (!res?.csrf_token) {
          throw new Error("Missing CSRF token.");
        }
        return res.csrf_token;
      }),
    );
  }

  private protectedWrite<T>(
    method: "POST" | "PATCH" | "DELETE",
    path: string,
    body?: unknown,
  ): Observable<T> {
    let url: string;
    try {
      url = this.resolveSameOriginUrl(path);
    } catch (e) {
      return throwError(() => e);
    }

    const idempotencyKey = newIdempotencyKey();
    return this.fetchCsrfToken().pipe(
      switchMap((csrfToken) => {
        const headers = new HttpHeaders({
          "X-CSRFToken": csrfToken,
          "X-Idempotency-Key": idempotencyKey,
        });
        return this.http
          .request<T>(method, url, {
            body: body !== undefined ? body : null,
            headers,
            withCredentials: true,
          })
          .pipe(
            retry({
              count: MAX_WRITE_RETRIES,
              delay: (error) => {
                const check = this.isRetryableWriteError(error);
                if (!check.retryable) {
                  return throwError(() => error);
                }
                return check.delayMs > 0 ? timer(check.delayMs) : of(0);
              },
            }),
          );
      }),
      catchError((err) => this.translateError(err)),
    );
  }

  // --- Auth & Session ---

  getSession(): Observable<AuthSessionPayload> {
    return this.getJson<AuthSessionPayload>("/auth/session");
  }

  getAuthChallenge(): Observable<AuthChallenge> {
    return this.getJson<{ csrf_token: string; nonce?: string }>("/auth/csrf").pipe(
      map((res) => {
        if (!res?.csrf_token || !res?.nonce) {
          throw new Error("Could not initialize Google sign-in challenge.");
        }
        return { csrfToken: res.csrf_token, nonce: res.nonce };
      }),
    );
  }

  signInWithGoogle(credential: string, csrfToken: string): Observable<AuthSessionPayload> {
    let url: string;
    try {
      url = this.resolveSameOriginUrl("/auth/session");
    } catch (e) {
      return throwError(() => e);
    }
    return this.http
      .post<AuthSessionPayload>(
        url,
        { credential },
        {
          withCredentials: true,
          headers: new HttpHeaders({ "X-CSRFToken": csrfToken }),
        },
      )
      .pipe(catchError((err) => this.translateError(err)));
  }

  confirmAccountLink(linkToken: string, csrfToken: string): Observable<AuthSessionPayload> {
    let url: string;
    try {
      url = this.resolveSameOriginUrl("/auth/session");
    } catch (e) {
      return throwError(() => e);
    }
    return this.http
      .post<AuthSessionPayload>(
        url,
        { confirm_link: true, link_token: linkToken },
        {
          withCredentials: true,
          headers: new HttpHeaders({ "X-CSRFToken": csrfToken }),
        },
      )
      .pipe(catchError((err) => this.translateError(err)));
  }

  cancelAccountLink(csrfToken: string): Observable<{ authenticated: boolean; link_cancelled: boolean }> {
    let url: string;
    try {
      url = this.resolveSameOriginUrl("/auth/session");
    } catch (e) {
      return throwError(() => e);
    }
    return this.http
      .post<{ authenticated: boolean; link_cancelled: boolean }>(
        url,
        { cancel_link: true },
        {
          withCredentials: true,
          headers: new HttpHeaders({ "X-CSRFToken": csrfToken }),
        },
      )
      .pipe(catchError((err) => this.translateError(err)));
  }

  logout(): Observable<{ authenticated: boolean; logged_out: boolean }> {
    return this.protectedWrite<{ authenticated: boolean; logged_out: boolean }>(
      "DELETE",
      "/auth/session",
    );
  }

  // --- Companies & Search ---

  getCompanies(query = ""): Observable<Company[]> {
    let params = new HttpParams().set("active_only", "true");
    const trimmed = query.trim();
    if (trimmed) {
      params = params.set("q", trimmed);
    }
    return this.getJson<CompanyRow[]>("/companies", params).pipe(
      map((rows) =>
        (rows ?? [])
          .filter((row) => row.is_active && isValidHttpUrl(row.career_url))
          .map((row) => ({
            id: row.id,
            name: row.name,
            url: row.career_url,
          })),
      ),
    );
  }

  // --- Subscriptions ---

  getSubscriptions(userId: string): Observable<SubscriptionRow[]> {
    const params = new HttpParams()
      .set("active_only", "true")
      .set("limit", "500")
      .set("user_id", userId);
    return this.getJson<SubscriptionRow[]>("/subscriptions", params).pipe(
      map((rows) => (rows ?? []).filter((row) => row.user_id === userId && row.is_active)),
    );
  }

  createSubscription(userId: string, companyId: string): Observable<SubscriptionRow> {
    return this.protectedWrite<SubscriptionRow>("POST", "/subscriptions", {
      user_id: userId,
      company_id: companyId,
    });
  }

  deleteSubscription(
    subscriptionId: string,
  ): Observable<{ deleted: boolean; subscription_id: string }> {
    return this.protectedWrite<{ deleted: boolean; subscription_id: string }>(
      "DELETE",
      `/subscriptions/${encodeURIComponent(subscriptionId)}`,
    );
  }

  // --- User Preferences & Notifications ---

  getUserProfile(userId: string): Observable<UserProfile> {
    return this.getJson<UserProfile>(`/users/${encodeURIComponent(userId)}`);
  }

  updateUserProfile(userId: string, patch: UserProfilePatch): Observable<UserProfile> {
    return this.protectedWrite<UserProfile>(
      "PATCH",
      `/users/${encodeURIComponent(userId)}`,
      patch,
    );
  }

  // --- Company Discovery ---

  submitDiscoveryTask(name: string, url?: string): Observable<DiscoveryTask> {
    const body = url ? { name, url } : { name };
    return this.protectedWrite<DiscoveryTaskPayload>("POST", "/discovery/tasks", body).pipe(
      map((row) => ({
        id: row.id,
        name: row.name,
        url: row.url ?? undefined,
      })),
    );
  }

  getDiscoveryTask(taskId: string): Observable<DiscoveryTaskPayload> {
    return this.getJson<DiscoveryTaskPayload>(
      `/discovery/tasks/${encodeURIComponent(taskId)}`,
    ).pipe(
      mergeMap((row) => {
        if (row.status === "Failed") {
          return throwError(
            () =>
              new Error(
                row.error ||
                  "Verification failed. Check the company name and URL or try manual entry.",
              ),
          );
        }
        return of(row);
      }),
    );
  }

  confirmDiscoveryTask(taskId: string): Observable<CompanyRow> {
    return this.protectedWrite<CompanyRow>(
      "POST",
      `/discovery/tasks/${encodeURIComponent(taskId)}/confirm`,
      {},
    );
  }
}

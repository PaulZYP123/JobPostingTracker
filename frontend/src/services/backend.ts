import {
  Expired,
  validUrl,
  type AuthChallenge,
  type Company,
  type Review,
  type Service,
  type Stage,
  type Task,
} from "./types.ts";

type Actor = {
  authenticated: boolean;
  user_id: string;
  email: string;
  is_staff?: boolean;
};
type Row = { id: string; name: string; career_url: string; is_active: boolean };
type Subscription = Omit<Row, "name"> & {
  company_id: string;
  company_name: string | null;
  user_id: string;
};
type CsrfPayload = { csrf_token: string; nonce?: string };
type ErrorPayload = { detail?: string; error_code?: string; retryable?: boolean };
type DiscoveryReviewPayload = {
  name: string;
  url: string;
  location?: string | null;
  existing_id?: string | null;
};
type DiscoveryTaskPayload = {
  id: string;
  name: string;
  url?: string | null;
  status: Stage | "Failed";
  review?: DiscoveryReviewPayload | null;
  error?: string | null;
};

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

class RetryableHttpError extends Error {
  readonly retryAfterMs: number;
  constructor(message: string, retryAfterMs: number) {
    super(message);
    this.retryAfterMs = retryAfterMs;
  }
}

export function createBackend(
  gateway?: string,
  googleClientId?: string,
): Service {
  const base = (gateway || "/api/v1").replace(/\/$/, "");
  let actor: Actor | null = null;
  let pendingLoginCsrf: string | null = null;
  const following = new Map<string, string>();
  const discoveryCache = new Map<string, DiscoveryTaskPayload>();

  async function request<T>(
    path: string,
    init: RequestInit = {},
    allowRetryMetadata = false,
  ): Promise<T> {
    const url = new URL(base + path, location.origin);
    if (url.origin !== location.origin)
      throw Error("Same-origin API required.");
    const res = await fetch(url, {
      ...init,
      mode: "same-origin",
      credentials: "same-origin",
      cache: "no-store",
    });
    const isJson = res.headers
      .get("content-type")
      ?.includes("application/json");
    if (res.status === 401)
      throw new Expired("Check your session and gateway connection.");
    if (!res.ok) {
      const payload: ErrorPayload | null = isJson
        ? await res.json().catch(() => null)
        : null;
      const retryHeader = res.headers.get("X-Retryable") === "true";
      const isRetryable =
        allowRetryMetadata &&
        (RETRYABLE_STATUSES.has(res.status) ||
          (res.status === 409 &&
            payload?.error_code === "idempotency_in_progress") ||
          (retryHeader && res.status !== 403 && res.status !== 422));
      if (isRetryable) {
        const retryAfterSec = Number(res.headers.get("Retry-After") || "1");
        const retryAfterMs = Number.isFinite(retryAfterSec)
          ? Math.min(2000, Math.max(0, retryAfterSec * 1000))
          : 500;
        throw new RetryableHttpError(
          payload?.detail || "Request failed (" + res.status + "). Please retry.",
          retryAfterMs,
        );
      }
      if (res.status === 409) {
        if (payload?.error_code === "idempotency_conflict")
          throw Error("Conflicting request. Please reload and try again.");
        throw Error(
          payload?.detail || "Subscription already exists. Reload to sync.",
        );
      }
      if (res.status === 403 && payload?.error_code === "csrf_failed")
        throw Error("Security check failed. Please retry.");
      throw Error(
        payload?.detail || "Request failed (" + res.status + "). Please retry.",
      );
    }
    if (!isJson) throw Error("Check the API proxy. Expected JSON.");
    return res.json();
  }

  async function session() {
    if (!gateway) throw Error("Account services are unavailable.");
    const current = await request<Actor>("/auth/session");
    if (!actor || !current.authenticated || current.user_id !== actor.user_id)
      throw new Expired("Session changed. Please reload.");
    return current.user_id;
  }

  async function write<T>(path: string, method: string, body?: object) {
    if (!gateway || !actor?.authenticated)
      throw Error("Account services are unavailable.");
    const { csrf_token } = await request<CsrfPayload>("/auth/csrf");
    if (!csrf_token) throw Error("Missing CSRF token.");
    await session();
    const idempotencyKey = newIdempotencyKey();
    const headers: Record<string, string> = {
      "X-CSRFToken": csrf_token,
      "X-Idempotency-Key": idempotencyKey,
    };
    if (body !== undefined) headers["Content-Type"] = "application/json";

    for (let attempt = 0; ; attempt++) {
      try {
        return await request<T>(
          path,
          {
            method,
            body: body !== undefined ? JSON.stringify(body) : undefined,
            headers,
          },
          true,
        );
      } catch (err) {
        if (
          err instanceof RetryableHttpError &&
          attempt < MAX_WRITE_RETRIES
        ) {
          if (err.retryAfterMs > 0) {
            await new Promise((resolve) =>
              setTimeout(resolve, err.retryAfterMs),
            );
          }
          continue;
        }
        throw err;
      }
    }
  }

  function company(row: Subscription): Company {
    return {
      id: row.company_id,
      name: row.company_name || row.company_id,
      url: row.career_url,
    };
  }

  async function catalog(query = "", signal?: AbortSignal) {
    const params = new URLSearchParams({ active_only: "true" });
    if (query) params.set("q", query.trim());
    const rows = await request<Row[]>("/companies?" + params, { signal });
    return rows
      .filter(
        (r) => r.is_active && !following.has(r.id) && validUrl(r.career_url),
      )
      .map((r) => ({ id: r.id, name: r.name, url: r.career_url }));
  }

  async function syncSubscriptions(): Promise<Company[]> {
    return readSubscriptions(await session());
  }

  async function readSubscriptions(uid: string): Promise<Company[]> {
    const rows = await request<Subscription[]>(
      "/subscriptions?active_only=true&limit=500&user_id=" +
        encodeURIComponent(uid),
    );
    const mine = rows.filter((r) => r.user_id === uid && r.is_active);
    following.clear();
    for (const r of mine) following.set(r.company_id, r.id);
    return mine.map(company);
  }

  async function authChallenge(): Promise<AuthChallenge> {
    if (!gateway) throw Error("Account services are unavailable.");
    const data = await request<CsrfPayload>("/auth/csrf");
    if (!data.csrf_token || !data.nonce)
      throw Error("Could not initialize sign-in challenge.");
    pendingLoginCsrf = data.csrf_token;
    return { csrfToken: data.csrf_token, nonce: data.nonce };
  }

  return {
    async restore(onSession) {
      const account = this.current().then((user) => {
        onSession(user);
        return user ? readSubscriptions(user.id) : [];
      });
      // Wait for both branches so a late response cannot overwrite a retry.
      const [subscriptions, companies] = await Promise.allSettled([account, catalog()]);
      if (subscriptions.status === "rejected") throw subscriptions.reason;
      if (companies.status === "rejected") throw companies.reason;
      // The catalog may have arrived before the subscription list.
      return {
        mine: subscriptions.value,
        others: companies.value.filter((c) => !following.has(c.id)),
      };
    },
    async current() {
      following.clear();
      actor = gateway ? await request<Actor>("/auth/session") : null;
      if (!actor?.authenticated || !actor.user_id || !actor.email) return null;
      return {
        id: actor.user_id,
        email: actor.email,
        name: actor.email.split("@")[0],
      };
    },
    authChallenge,
    async google(credential?: string) {
      if (!gateway) throw Error("Account services are unavailable.");
      if (!credential) {
        if (!googleClientId)
          throw Error(
            "Google sign-in is not configured (set VITE_GOOGLE_OAUTH_CLIENT_ID).",
          );
        throw Error("Complete sign-in using the Google button.");
      }
      const csrfToken = pendingLoginCsrf;
      if (!csrfToken)
        throw Error("Sign-in challenge expired. Close and reopen Sign In.");
      pendingLoginCsrf = null;
      const loggedIn = await request<Actor>("/auth/session", {
        method: "POST",
        body: JSON.stringify({ credential }),
        headers: {
          "X-CSRFToken": csrfToken,
          "Content-Type": "application/json",
        },
      });
      if (!loggedIn.authenticated || !loggedIn.user_id || !loggedIn.email)
        throw Error("Google sign-in failed.");
      actor = loggedIn;
    },
    async alerts(enabled) {
      const uid = await session();
      const path = "/users/" + encodeURIComponent(uid);
      type Profile = { notification_turned_on: boolean };
      const profile = enabled === undefined
        ? await request<Profile>(path)
        : await write<Profile>(path, "PATCH", { notification_turned_on: enabled });
      if (typeof profile.notification_turned_on !== "boolean")
        throw Error("Email alert settings are unavailable.");
      return profile.notification_turned_on;
    },
    async logout() {
      await write("/auth/session", "DELETE");
      actor = null;
      pendingLoginCsrf = null;
      following.clear();
      discoveryCache.clear();
    },
    subscriptions: syncSubscriptions,
    discover: () => catalog(),
    search: catalog,
    async subscribe(id) {
      const row = await write<Subscription>("/subscriptions", "POST", {
        user_id: actor?.user_id,
        company_id: id,
      });
      following.set(id, row.id);
      return company(row);
    },
    async unsubscribe(id) {
      const key = following.get(id);
      if (!key) throw Error("Subscription missing. Reload to sync.");
      await write("/subscriptions/" + encodeURIComponent(key), "DELETE");
      following.delete(id);
    },
    async submit(name: string, url?: string): Promise<Task> {
      const body = url ? { name, url } : { name };
      const row = await write<DiscoveryTaskPayload>(
        "/discovery/tasks",
        "POST",
        body,
      );
      discoveryCache.set(row.id, row);
      return {
        id: row.id,
        name: row.name,
        url: row.url ?? undefined,
      };
    },
    async status(id: string): Promise<Stage> {
      const row = await request<DiscoveryTaskPayload>(
        "/discovery/tasks/" + encodeURIComponent(id),
      );
      discoveryCache.set(id, row);
      if (row.status === "Failed") {
        throw Error(
          row.error ||
            "Verification failed. Check the company name and URL or try manual entry.",
        );
      }
      return row.status;
    },
    async result(id: string): Promise<Review> {
      const row =
        discoveryCache.get(id) ??
        (await request<DiscoveryTaskPayload>(
          "/discovery/tasks/" + encodeURIComponent(id),
        ));
      const review = row.review;
      if (!review || !review.name || !review.url)
        throw Error("Verification result is unavailable.");
      return {
        name: review.name,
        url: review.url,
        location: review.location ?? undefined,
        existingId: review.existing_id ?? undefined,
      };
    },
    async confirm(id: string): Promise<Company> {
      const row = await write<Row>(
        "/discovery/tasks/" + encodeURIComponent(id) + "/confirm",
        "POST",
        {},
      );
      discoveryCache.delete(id);
      // Sync subscription IDs so immediate unsubscribe knows the created subscription record ID.
      await syncSubscriptions().catch(() => undefined);
      return { id: row.id, name: row.name, url: row.career_url };
    },
  };
}

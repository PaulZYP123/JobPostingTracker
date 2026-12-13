import { Expired, validUrl, type Service, type Company } from "./types.ts";

type Actor = { authenticated: boolean; user_id: string; email: string };
type Row = { id: string; name: string; career_url: string; is_active: boolean };
type Subscription = Omit<Row, "name"> & {
  company_id: string;
  company_name: string | null;
  user_id: string;
};

export function createBackend(gateway?: string): Service {
  const base = (gateway || "/api/v1").replace(/\/$/, "");
  let actor: Actor | null = null;
  const following = new Map<string, string>();

  async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
    const url = new URL(base + path, location.origin);
    if (url.origin !== location.origin)
      throw Error("Same-origin API required.");
    const res = await fetch(url, {
      ...init,
      mode: "same-origin",
      credentials: "same-origin",
      cache: "no-store",
    });
    if (res.status === 401)
      throw new Expired("Check your session and gateway connection.");
    if (res.status === 409)
      throw Error("Subscription already exists. Reload to sync.");
    if (!res.ok)
      throw Error("Request failed (" + res.status + "). Please retry.");
    if (!res.headers.get("content-type")?.includes("application/json"))
      throw Error("Check the API proxy. Expected JSON.");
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
    const { csrf_token } = await request<{ csrf_token: string }>("/auth/csrf");
    if (!csrf_token) throw Error("Missing CSRF token.");
    await session();
    return request<T>(path, {
      method,
      body: JSON.stringify(body),
      headers: {
        "X-CSRFToken": csrf_token,
        "Content-Type": "application/json",
      },
    });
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

  async function unavailable(): Promise<never> {
    throw Error("This feature is available only in the demo.");
  }

  return {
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
    async logout() {
      await write("/auth/session", "DELETE");
      actor = null;
      following.clear();
    },
    async subscriptions() {
      const uid = await session();
      const rows = await request<Subscription[]>(
        "/subscriptions?active_only=true&limit=500&user_id=" +
          encodeURIComponent(uid),
      );
      const mine = rows.filter((r) => r.user_id === uid && r.is_active);
      following.clear();
      for (const r of mine) following.set(r.company_id, r.id);
      return mine.map(company);
    },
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
    google: unavailable,
    submit: unavailable,
    status: unavailable,
    result: unavailable,
    confirm: unavailable,
  };
}

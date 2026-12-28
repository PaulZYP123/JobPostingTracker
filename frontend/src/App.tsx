import { useState, useRef, useCallback, useEffect } from "react";
import {
  BriefcaseBusiness,
  Search,
  Plus,
  ChevronDown,
  RefreshCw,
  Bell,
  Compass,
  X,
} from "lucide-react";
import { api, demo, gatewayEnabled, googleClientId, preview } from "./services";
import { Expired, type Company, type User, type Task } from "./services/types";
import { Card } from "./components/Card";
import { Add } from "./components/Add";
import { Dialog } from "./components/Dialog";
import { GoogleSignIn } from "./components/GoogleSignIn";
import { useSearch } from "./hooks/useSearch";
type Intent = "search" | "add" | "refresh" | "collapse" | Company | null;
const pendingKey = (user: User) =>
  "jpt.task." + (demo ? "demo." : "api.") + user.id;
export default function App() {
  const canSignIn = demo || gatewayEnabled;
  const [user, setUser] = useState<User | null>(null),
    [mine, setMine] = useState(preview.mine),
    [others, setOthers] = useState(preview.others);
  const [busy, setBusy] = useState("load"),
    [error, setError] = useState(""),
    [notice, setNotice] = useState(""),
    [collapsed, collapse] = useState(false);
  const [alerts, setAlerts] = useState<boolean>();
  const [login, setLogin] = useState(false),
    [adding, add] = useState(false),
    [resume, setResume] = useState<Task>(),
    [profile, menu] = useState(false);
  const [query, type] = useState(""),
    [open, show] = useState(false);
  const input = useRef<HTMLInputElement>(null),
    intent = useRef<Intent>(null);
  const expire = useCallback((e?: Error) => {
    setUser(null);
    setMine(preview.mine);
    setOthers(preview.others);
    menu(false);
    type("");
    show(false);
    add(false);
    setResume(undefined);
    intent.current = null;
    collapse(false);
    setNotice("");
    setLogin(!!e);
    setError(e?.message ?? "");
  }, []);
  const { result, retry } = useSearch(
    (user || !demo) && open ? query : "",
    mine,
    expire,
  );
  useEffect(() => {
    const id = setTimeout(() => setNotice(""), 3000);
    return () => clearTimeout(id);
  }, [notice]);
  const perform = useCallback(
    async (label: string, operation: () => Promise<void>) => {
      setBusy(label);
      setError("");
      try {
        await operation();
      } catch (e) {
        if (e instanceof Expired) expire(e);
        else setError((e as Error).message);
      } finally {
        setBusy("");
      }
    },
    [expire],
  );
  const load = useCallback(async () => {
    let current: User | null = null;
    if (api.restore) {
      const lists = await api.restore((account) => {
        current = account;
        if (!account) return expire();
        setUser(account);
        setLogin(false);
      });
      setMine(lists.mine);
      setOthers(lists.others);
    } else {
      current = await api.current();
      if (!current) return expire();
      setUser(current);
      setLogin(false);
      setMine(await api.subscriptions());
      setOthers(await api.discover());
    }
    if (!current) return;
    const saved = sessionStorage.getItem(pendingKey(current));
    if (saved) {
      setResume(JSON.parse(saved));
      add(true);
    }
  }, [expire]);
  useEffect(() => {
    void perform("load", load);
  }, [load, perform]);
  const getAuthChallenge = useCallback(async () => {
    if (!api.authChallenge)
      throw Error("Authentication challenge is unavailable.");
    return api.authChallenge();
  }, []);
  const handleGoogleCredential = useCallback(
    async (credential: string) => {
      await perform("login", async () => {
        await api.google(credential);
        await load();
      });
    },
    [load, perform],
  );
  const handleLoginError = useCallback((message: string) => {
    setError(message);
  }, []);
  function saved(c: Company) {
    setMine((list) => [c, ...list.filter((x) => x.id !== c.id)]);
    setOthers((list) => list.filter((x) => x.id !== c.id));
    setNotice("Subscribed to " + c.name);
    collapse(false);
    show(false);
    type("");
    add(false);
    setResume(undefined);
  }
  function act(action: Intent) {
    if (!user && (demo || (action !== "search" && action !== "refresh"))) {
      intent.current = action;
      setError("");
      setLogin(true);
      return;
    }
    if (action === "search") {
      input.current?.focus();
      show(true);
    } else if (action === "add") {
      show(false);
      add(true);
    } else if (action === "collapse") collapse(!collapsed);
    else if (action === "refresh")
      void perform("refresh", async () => setOthers(await api.discover()));
    else if (action) {
      const active = mine.some((c) => c.id === action.id);
      void perform(action.id, async () => {
        if (!active) return saved(await api.subscribe(action.id));
        await api.unsubscribe(action.id);
        setMine((list) => list.filter((c) => c.id !== action.id));
        setOthers((list) => [action, ...list].slice(0, demo ? 9 : undefined));
        setNotice("Unsubscribed from " + action.name);
      });
    }
  }
  useEffect(() => {
    if (!user || login || busy || !intent.current) return;
    const action = intent.current;
    intent.current = null;
    // Never replay a preview mutation against a potentially different account.
    if (typeof action === "string") act(action);
    else setNotice("Signed in. Choose a company to update your subscriptions.");
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [user, login, busy]);
  function card(c: Company, active = false) {
    return (
      <Card
        key={c.id}
        c={c}
        active={active}
        browseOnly={!canSignIn && !user}
        busy={busy}
        change={() => act(c)}
      />
    );
  }
  const alert = error && (
    <div role="alert">
      {error}{" "}
      <button disabled={!!busy} onClick={() => perform("load", load)}>
        Reload
      </button>
    </div>
  );
  return (
    <>
      <header>
        <div className="wrap row">
          <div className="brand">
            <i>
              <BriefcaseBusiness />
            </i>
            JobPostingTracker
          </div>
          {demo && <small>Demo mode</small>}
          {user ? (
            <div
              className="profile"
              onKeyDown={(e) => {
                if (e.key === "Escape") menu(false);
              }}
              onBlur={(e) => {
                if (!e.currentTarget.contains(e.relatedTarget)) menu(false);
              }}
            >
              <button aria-expanded={profile} onClick={() => {
                menu(!profile);
                if (!profile && api.alerts) {
                  setAlerts(undefined);
                  void perform("alerts", async () => setAlerts(await api.alerts!()));
                }
              }}>
                <i>
                  {user.name
                    .split(" ")
                    .map((n) => n[0])
                    .join("")
                    .slice(0, 2)}
                </i>
                <ChevronDown />
              </button>
              {profile && (
                <aside>
                  {user.email}
                  {api.alerts && (
                    <button
                      disabled={!!busy || alerts === undefined}
                      onClick={() => perform("alerts", async () => {
                        const enabled = await api.alerts!(!alerts);
                        setAlerts(enabled);
                        setNotice(enabled ? "Email alerts enabled" : "Email alerts disabled");
                      })}
                    >
                      <Bell />
                      {alerts === undefined ? "Email alerts" : alerts ? "Turn off email alerts" : "Turn on email alerts"}
                    </button>
                  )}
                  <button
                    disabled={!!busy}
                    onClick={() =>
                      perform("logout", async () => {
                        await api.logout();
                        expire();
                        if (!demo) setOthers(await api.discover());
                      })
                    }
                  >
                    Sign Out
                  </button>
                </aside>
              )}
            </div>
          ) : canSignIn ? (
            <button
              disabled={!!busy}
              className="primary"
              onClick={() => act(null)}
            >
              {busy === "load" ? "Checking session…" : "Sign In"}
            </button>
          ) : (
            <small>Browse only</small>
          )}
        </div>
      </header>
      <main className="wrap">
        <section className="hero">
          <h1>{user || canSignIn ? "Track companies" : "Explore companies"}</h1>
          <p>
            {user || canSignIn
              ? "Get email alerts when companies you follow post new jobs."
              : "Browse live career pages. Email subscriptions require a connected account."}
          </p>
          <div className="tools">
            <div
              className="search"
              onBlur={(e) => {
                if (!e.currentTarget.contains(e.relatedTarget)) show(false);
              }}
              onKeyDown={(e) => {
                if (e.key === "Escape") show(false);
              }}
            >
              <Search />
              <input
                ref={input}
                disabled={busy === "load" || (!!busy && !user)}
                readOnly={demo && !user}
                aria-label="Search companies"
                placeholder="Search for a company…"
                value={query}
                onClick={() => act("search")}
                onFocus={() => (user || !demo) && show(true)}
                onKeyDown={(e) => {
                  if (
                    demo &&
                    !user &&
                    (e.key === "Enter" || e.key.length === 1)
                  )
                    act("search");
                }}
                onChange={(e) => {
                  type(e.target.value);
                  show(true);
                }}
              />
              {query && (
                <button aria-label="Clear" onClick={() => type("")}>
                  <X />
                </button>
              )}
              {(user || !demo) && open && query.trim() && (
                <aside
                  className="results"
                  onMouseDown={(e) => e.preventDefault()}
                >
                  {!result ? (
                    "Searching…"
                  ) : result.error ? (
                    <button onClick={retry}>{result.error} · Retry</button>
                  ) : result.items.length ? (
                    result.items.map((c) => card(c))
                  ) : (
                    "No matching companies"
                  )}
                  {canSignIn && (
                    <button onClick={() => act("add")}>
                      <Plus /> Add New Company
                    </button>
                  )}
                </aside>
              )}
            </div>
            {canSignIn && (
              <button
                disabled={!!busy}
                className="primary"
                onClick={() => act("add")}
              >
                <Plus />
                Add Company
              </button>
            )}
          </div>
        </section>
        {!login && alert}
        {busy === "load" ? (
          <p role="status">Loading companies…</p>
        ) : (
          <>
            {(demo || user) && (
              <>
                <div className="row heading">
                  <h2>
                    <Bell />
                    My Subscriptions <em>{mine.length}</em>
                  </h2>
                  {!user && <small>Examples</small>}
                  <button
                    aria-label="Toggle subscriptions"
                    aria-expanded={!collapsed}
                    onClick={() => act("collapse")}
                  >
                    <ChevronDown
                      style={{ transform: collapsed ? "rotate(-90deg)" : "" }}
                    />
                  </button>
                </div>
                {!collapsed &&
                  (mine.length ? (
                    <div className="grid">{mine.map((c) => card(c, true))}</div>
                  ) : (
                    <p>Subscribe to a company below to start tracking.</p>
                  ))}
              </>
            )}
            <div className="row heading">
              <h2>
                <Compass />
                Discover Companies
              </h2>
              <button disabled={!!busy} onClick={() => act("refresh")}>
                <RefreshCw />
                {busy === "refresh" ? "Refreshing…" : "Refresh"}
              </button>
            </div>
            {others.length ? (
              <div className="grid">{others.map((c) => card(c))}</div>
            ) : (
              <p>No more companies to show.</p>
            )}
          </>
        )}
      </main>
      {notice && (
        <div className="toast" role="status">
          {notice}
        </div>
      )}
      {login && canSignIn && (
        <Dialog
          title="Sign in to JobPostingTracker"
          locked={!!busy}
          close={() => {
            intent.current = null;
            setLogin(false);
            setError("");
          }}
        >
          {demo ? (
            <p>
              Simulated Google sign-in. This demo uses a local profile and sends
              no email.
            </p>
          ) : (
            <p>
              Sign in with your Google account to follow companies and manage
              job alerts.
            </p>
          )}
          {error && <p role="alert">{error}</p>}
          {demo ? (
            <button
              className="primary"
              disabled={!!busy}
              onClick={() =>
                perform("login", async () => {
                  await api.google();
                  await load();
                })
              }
            >
              Continue with Google (mock)
            </button>
          ) : (
            <GoogleSignIn
              clientId={googleClientId}
              busy={!!busy}
              getChallenge={getAuthChallenge}
              onCredential={handleGoogleCredential}
              onError={handleLoginError}
            />
          )}
        </Dialog>
      )}
      {user && adding && (
        <Add
          initial={query.trim()}
          storageKey={pendingKey(user)}
          resume={resume}
          close={() => {
            add(false);
            setResume(undefined);
          }}
          success={saved}
          expire={expire}
        />
      )}
    </>
  );
}

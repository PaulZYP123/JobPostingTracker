import { useEffect, useState } from "react";
import { api, demo, watch } from "../services";
import {
  Expired,
  validUrl,
  type Company,
  type Review,
  type Task,
} from "../services/types";
import { Dialog } from "./Dialog";
export function Add({
  initial,
  resume,
  storageKey,
  close,
  success,
  expire,
}: {
  initial: string;
  resume?: Task;
  storageKey: string;
  close: () => void;
  success: (c: Company) => void;
  expire: (e: Error) => void;
}) {
  const [manual, setManual] = useState(!!resume?.url),
    [name, setName] = useState(resume?.name ?? initial),
    [url, setUrl] = useState(resume?.url ?? "");
  const [task, setTask] = useState(resume),
    [review, setReview] = useState<Review>(),
    [stage, setStage] = useState(""),
    [error, setError] = useState(""),
    [busy, setBusy] = useState(false);
  function reset(mode = manual) {
    sessionStorage.removeItem(storageKey);
    setTask(undefined);
    setReview(undefined);
    setStage("");
    setError("");
    setManual(mode);
  }
  useEffect(() => {
    if (!task) return;
    const ctl = new AbortController();
    watch(task.id, ctl.signal, setStage)
      .then((r) => {
        if (!ctl.signal.aborted) setReview(r);
      })
      .catch((e) => {
        if (ctl.signal.aborted) return;
        if (e instanceof Expired) return expire(e);
        setError(e.message);
        setStage("Failed");
        sessionStorage.removeItem(storageKey);
      });
    return () => ctl.abort();
  }, [task, storageKey, expire]);
  async function run(confirm = false) {
    if (busy) return;
    if (!confirm && (!name.trim() || (manual && !validUrl(url.trim())))) {
      setError("Enter a company name and a valid HTTP or HTTPS careers URL.");
      return;
    }
    setBusy(true);
    setError("");
    try {
      if (confirm && task) {
        const c = await api.confirm(task.id);
        sessionStorage.removeItem(storageKey);
        success(c);
      } else {
        const next = await api.submit(
          name.trim(),
          manual ? url.trim() : undefined,
        );
        sessionStorage.setItem(storageKey, JSON.stringify(next));
        setStage("Queued");
        setTask(next);
      }
    } catch (e) {
      if (e instanceof Expired) expire(e);
      else setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }
  return (
    <Dialog
      title="Add New Company"
      locked={busy}
      close={() => {
        reset();
        close();
      }}
    >
      {demo && (
        <p>
          Demo mode · Discovery and verification are simulated. New AI results
          use example.com.
        </p>
      )}
      <div className="tabs">
        {["AI Discovery", "Manual Entry"].map((label, i) => (
          <button
            key={label}
            disabled={busy}
            aria-pressed={manual === !!i}
            onClick={() => reset(!!i)}
          >
            {label}
          </button>
        ))}
      </div>
      {error && <p role="alert">{error}</p>}
      {review ? (
        <>
          <p>
            {review.existingId
              ? "Already registered. Use this existing company?"
              : "Is this the company you want to subscribe to?"}
          </p>
          <h3>
            {review.name} {review.location}
          </h3>
          <a href={review.url} target="_blank" rel="noreferrer">
            {review.url} ↗
          </a>
          <p>
            {demo ? "Simulated verification passed" : "Verified"} · {stage}
          </p>
          <div className="actions">
            <button disabled={busy} onClick={() => reset()}>
              Reject & edit
            </button>
            <button
              disabled={busy}
              onClick={() => {
                reset();
                void run();
              }}
            >
              Retry
            </button>
            <button
              className="primary"
              disabled={busy}
              onClick={() => run(true)}
            >
              {busy ? "Saving…" : "Confirm & Subscribe"}
            </button>
          </div>
        </>
      ) : task && stage !== "Failed" ? (
        <p role="status">{stage}…</p>
      ) : (
        <form
          onSubmit={(e) => {
            e.preventDefault();
            void run();
          }}
        >
          <label>
            Company name
            <input
              required
              maxLength={100}
              value={name}
              onChange={(e) => setName(e.target.value)}
            />
          </label>
          {manual && (
            <label>
              Career site URL
              <input
                required
                type="url"
                placeholder="https://company.com/careers"
                value={url}
                onChange={(e) => setUrl(e.target.value)}
              />
            </label>
          )}
          <button disabled={busy} className="primary">
            {busy ? "Submitting…" : manual ? "Verify site" : "Discover site"}
          </button>
        </form>
      )}
    </Dialog>
  );
}

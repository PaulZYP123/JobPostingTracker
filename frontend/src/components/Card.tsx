import { ArrowUpRight, Check, Plus } from "lucide-react";
import { validUrl, type Company } from "../services/types";
const colors = [
  "#1764d9",
  "#6551d9",
  "#00866d",
  "#db4840",
  "#202636",
  "#c2591b",
];
export function Identity({ c }: { c: Company }) {
  return (
    <>
      <span
        className="logo"
        aria-hidden
        style={{
          background:
            colors[
              Array.from(c.id).reduce((n, ch) => n + ch.charCodeAt(0), 0) %
                colors.length
            ],
        }}
      >
        {c.name[0].toUpperCase()}
      </span>
      <div className="identity">
        <strong>{c.name}</strong>
        {validUrl(c.url) && (
          <a href={c.url} title={c.url} target="_blank" rel="noreferrer">
            {new URL(c.url).hostname}
            <ArrowUpRight size={14} />
          </a>
        )}
      </div>
    </>
  );
}
export function Card({
  c,
  browseOnly,
  active,
  busy,
  change,
}: {
  c: Company;
  browseOnly?: boolean;
  active: boolean;
  busy: string;
  change: () => void;
}) {
  return (
    <article>
      <Identity c={c} />
      {!browseOnly && (
        <button
          className={active ? "following" : "follow"}
          aria-label={(active ? "Unsubscribe from " : "Subscribe to ") + c.name}
          disabled={!!busy}
          onClick={change}
        >
          {busy === c.id ? (
            "Saving…"
          ) : active ? (
            <>
              <Check />
              <span>Subscribed</span>
              <b>Unsubscribe</b>
            </>
          ) : (
            <>
              <Plus /> Subscribe
            </>
          )}
        </button>
      )}
    </article>
  );
}

import { useEffect, useRef, useState } from "react";
import type { AuthChallenge } from "../services/types";

type GoogleCredentialResponse = { credential?: string };

interface GoogleAccountsId {
  initialize(config: {
    client_id: string;
    nonce: string;
    callback: (response: GoogleCredentialResponse) => void;
  }): void;
  renderButton(
    parent: HTMLElement,
    options: {
      theme?: string;
      size?: string;
      text?: string;
      width?: number;
    },
  ): void;
}

declare global {
  interface Window {
    google?: {
      accounts?: {
        id?: GoogleAccountsId;
      };
    };
  }
}

let gsiScriptPromise: Promise<void> | null = null;

function loadGoogleIdentityScript(): Promise<void> {
  if (window.google?.accounts?.id) return Promise.resolve();
  if (gsiScriptPromise) return gsiScriptPromise;
  gsiScriptPromise = new Promise<void>((resolve, reject) => {
    const existing = document.querySelector<HTMLScriptElement>(
      'script[src="https://accounts.google.com/gsi/client"]',
    );
    if (existing) {
      existing.addEventListener("load", () => resolve(), { once: true });
      existing.addEventListener(
        "error",
        () => reject(Error("Failed to load Google Sign-In.")),
        { once: true },
      );
      return;
    }
    const script = document.createElement("script");
    script.src = "https://accounts.google.com/gsi/client";
    script.async = true;
    script.defer = true;
    script.onload = () => resolve();
    script.onerror = () => {
      gsiScriptPromise = null;
      reject(Error("Failed to load Google Sign-In."));
    };
    document.head.appendChild(script);
  });
  return gsiScriptPromise;
}

export function GoogleSignIn({
  clientId,
  busy,
  getChallenge,
  onCredential,
  onError,
}: {
  clientId: string;
  busy: boolean;
  getChallenge: () => Promise<AuthChallenge>;
  onCredential: (credential: string) => Promise<void>;
  onError: (message: string) => void;
}) {
  const container = useRef<HTMLDivElement>(null);
  const [ready, setReady] = useState(false);

  useEffect(() => {
    if (!clientId) return;
    let cancelled = false;

    Promise.all([loadGoogleIdentityScript(), getChallenge()])
      .then(([, challenge]) => {
        if (cancelled) return;
        const gsi = window.google?.accounts?.id;
        const el = container.current;
        if (!gsi || !el) {
          onError("Google Sign-In is unavailable in this browser.");
          return;
        }
        el.innerHTML = "";
        gsi.initialize({
          client_id: clientId,
          nonce: challenge.nonce,
          callback: (response) => {
            if (!response.credential) {
              onError("Google sign-in did not return a credential.");
              return;
            }
            void onCredential(response.credential);
          },
        });
        gsi.renderButton(el, {
          theme: "outline",
          size: "large",
          text: "continue_with",
          width: 320,
        });
        setReady(true);
      })
      .catch((err: unknown) => {
        if (!cancelled)
          onError(
            err instanceof Error
              ? err.message
              : "Could not initialize Google Sign-In.",
          );
      });

    return () => {
      cancelled = true;
    };
  }, [clientId, getChallenge, onCredential, onError]);

  if (!clientId) {
    return (
      <p role="alert">
        Google sign-in is not configured. Set{" "}
        <code>VITE_GOOGLE_OAUTH_CLIENT_ID</code> when building the frontend.
      </p>
    );
  }

  return (
    <div style={{ marginTop: 12 }}>
      {!ready && <p role="status">Loading Google Sign-In…</p>}
      <div
        ref={container}
        style={{
          pointerEvents: busy ? "none" : "auto",
          opacity: busy ? 0.6 : 1,
        }}
      />
    </div>
  );
}

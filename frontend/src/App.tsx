import { useEffect, useRef, useState } from "react";

import { API_CONFIG_ERROR } from "./api";
import ErrorBoundary from "./components/ErrorBoundary";
import Logo from "./components/Logo";
import Home from "./pages/Home";
import Room from "./pages/Room";
import type { Session } from "./types";

const SESSION_KEY = "pointgoblin.session";

// Token lifetimes from the backend: guest tokens live 12 hours and user
// tokens 24 hours. A stored session older than its token lifetime is
// discarded instead of being offered to a doomed reconnect.
const GUEST_MAX_AGE_MS = 12 * 60 * 60 * 1000;
const USER_MAX_AGE_MS = 24 * 60 * 60 * 1000;
// Tolerate small clock skew, but a savedAt far in the future is corrupt.
const MAX_FUTURE_SKEW_MS = 5 * 60 * 1000;

interface StoredSession {
  session: Session;
  savedAt: number;
}

// The session lives in sessionStorage, not localStorage: a refresh still
// restores the same participant, but closing the tab drops the token
// instead of leaving it readable by any script on the origin for days
// (B19). Older localStorage copies are migrated once and removed.
function storage(): Storage | null {
  try {
    return window.sessionStorage;
  } catch {
    return null;
  }
}

function isValidSession(value: unknown): value is Session {
  if (typeof value !== "object" || value === null) {
    return false;
  }
  const session = value as Record<string, unknown>;
  return (
    typeof session.token === "string" &&
    session.token.length >= 10 &&
    typeof session.name === "string" &&
    session.name.trim().length > 0 &&
    typeof session.code === "string" &&
    /^[A-Za-z0-9]{4,12}$/.test(session.code) &&
    typeof session.isHostAccount === "boolean"
  );
}

function loadSession(): Session | null {
  const store = storage();
  try {
    let raw = store?.getItem(SESSION_KEY) ?? null;
    if (!raw) {
      raw = window.localStorage.getItem(SESSION_KEY);
      if (raw) {
        store?.setItem(SESSION_KEY, raw);
        window.localStorage.removeItem(SESSION_KEY);
      }
    }
    if (!raw) {
      return null;
    }
    const stored: unknown = JSON.parse(raw);
    const candidate = stored as Partial<StoredSession> | null;
    const savedAt = candidate?.savedAt;
    // Shape is validated before anything is trusted (B7): a parseable but
    // wrong shape, a NaN or a future savedAt must not reach the socket.
    if (
      !candidate ||
      !isValidSession(candidate.session) ||
      typeof savedAt !== "number" ||
      !Number.isFinite(savedAt) ||
      savedAt > Date.now() + MAX_FUTURE_SKEW_MS
    ) {
      store?.removeItem(SESSION_KEY);
      return null;
    }
    const session = candidate.session;
    const maxAge = session.isHostAccount ? USER_MAX_AGE_MS : GUEST_MAX_AGE_MS;
    if (Date.now() - savedAt > maxAge) {
      store?.removeItem(SESSION_KEY);
      return null;
    }
    return { ...session, name: session.name.trim(), code: session.code.toUpperCase() };
  } catch {
    try {
      store?.removeItem(SESSION_KEY);
    } catch {
      // Storage unavailable; the in-memory session still works.
    }
    return null;
  }
}

function saveSession(session: Session | null) {
  try {
    const store = storage();
    window.localStorage.removeItem(SESSION_KEY);
    if (session === null) {
      store?.removeItem(SESSION_KEY);
    } else {
      const stored: StoredSession = { session, savedAt: Date.now() };
      store?.setItem(SESSION_KEY, JSON.stringify(stored));
    }
  } catch {
    // Storage can be unavailable (private mode, quotas). The session then
    // lives in memory only for this page.
  }
}

interface JoinIntent {
  mode: "create" | "join";
  register: boolean;
  code: string;
  explicit: boolean;
}

function readJoinIntent(): JoinIntent {
  const params = new URLSearchParams(window.location.search);
  const modeParam = params.get("mode");
  const rawCode = (params.get("code") ?? "")
    .replace(/[^A-Za-z0-9]/g, "")
    .toUpperCase()
    .slice(0, 6);
  return {
    mode: modeParam === "join" || rawCode ? "join" : "create",
    register: modeParam === "register",
    code: rawCode,
    // Only a join link can conflict with a saved session. A register
    // link is how the host arrived before creating the room, so after
    // a refresh it must return to that room, not ask which room the
    // host meant.
    explicit: modeParam === "join" || rawCode.length > 0,
  };
}

export default function App() {
  // Persisting the session is what makes a refresh safe: the same token
  // comes back, so a guest returns as the same participant identity and
  // still owns the vote they cast before the refresh, instead of
  // rejoining as a new guest and orphaning a phantom vote in the round.
  const [session, setSession] = useState<Session | null>(loadSession);
  const [intent] = useState<JoinIntent>(readJoinIntent);
  // An explicit join link must not be silently hijacked by a saved
  // session (B7). The user chooses which room they meant.
  const [intentResolved, setIntentResolved] = useState(false);
  const headingRef = useRef<HTMLHeadingElement>(null);

  const showIntentChoice =
    session !== null &&
    intent.explicit &&
    !intentResolved &&
    !(intent.code && intent.code === session.code && intent.mode === "join");

  useEffect(() => {
    if (showIntentChoice) {
      document.title = "Choose a room · PointGoblin";
      headingRef.current?.focus();
    }
  }, [showIntentChoice]);

  function updateSession(next: Session | null) {
    saveSession(next);
    setSession(next);
    setIntentResolved(true);
  }

  if (API_CONFIG_ERROR) {
    return (
      <main className="mx-auto flex min-h-dvh w-full max-w-2xl flex-col items-start justify-center gap-4 px-4 py-10 sm:px-6">
        <Logo />
        <h1 className="font-display text-title font-black break-words">
          The app is misconfigured.
        </h1>
        <p role="alert" className="max-w-md text-body text-inksoft">
          {API_CONFIG_ERROR}
        </p>
      </main>
    );
  }

  let content: React.ReactNode;
  if (session === null) {
    content = (
      <Home
        onSession={updateSession}
        initialMode={intent.mode}
        initialRegister={intent.register}
        initialCode={intent.code}
      />
    );
  } else if (showIntentChoice) {
    content = (
      <div className="mx-auto flex min-h-dvh w-full max-w-2xl flex-col px-4 sm:px-6">
        <header className="border-b-2 border-ink py-4">
          <Logo />
        </header>
        <main className="flex flex-1 flex-col items-start gap-4 py-10">
          <p className="pg-kicker text-brassdeep">Saved room found</p>
          <h1
            ref={headingRef}
            tabIndex={-1}
            className="font-display text-title font-black break-words outline-none"
          >
            You already have a saved room.
          </h1>
          <p className="max-w-md text-body leading-relaxed text-inksoft">
            This tab is saved into room{" "}
            <strong className="font-mono tracking-[0.2em] text-ink">{session.code}</strong> as{" "}
            {session.name}. The link you opened points at{" "}
            {intent.code ? (
              <>
                room <strong className="font-mono tracking-[0.2em] text-ink">{intent.code}</strong>
              </>
            ) : (
              "joining a room"
            )}
            . Which one did you mean?
          </p>
          <div className="flex flex-wrap gap-3">
            <button
              type="button"
              onClick={() => setIntentResolved(true)}
              className="pg-btn pg-print-sm min-h-11 bg-evergreen px-4 py-2.5 font-semibold text-paper hover:bg-felt"
            >
              Return to room {session.code}
            </button>
            <button
              type="button"
              onClick={() => updateSession(null)}
              className="pg-btn pg-print-sm min-h-11 bg-paper px-4 py-2.5 font-semibold text-ink hover:bg-parchment"
            >
              Leave the saved room and join another
            </button>
          </div>
          <p className="max-w-md text-small text-inksoft">
            Leaving forgets this tab's saved identity. Rejoining the old room later creates a new
            guest.
          </p>
        </main>
      </div>
    );
  } else {
    content = <Room session={session} onLeave={() => updateSession(null)} />;
  }

  return <ErrorBoundary onResetSession={() => updateSession(null)}>{content}</ErrorBoundary>;
}

import { useEffect, useRef, useState } from "react";

import { ApiProblem, createRoom, joinRoom, login, register } from "../api";
import Logo from "../components/Logo";
import { DECK, cardLabel } from "../deck";
import type { Session } from "../types";
import About from "./About";

interface HomeProps {
  onSession: (session: Session) => void;
  initialMode?: "create" | "join";
  initialRegister?: boolean;
  initialCode?: string;
}

type Mode = "create" | "join";

function DeckStrip() {
  const row = (hidden: boolean) => (
    <span aria-hidden={hidden} className="flex shrink-0 items-center">
      {DECK.concat(DECK).map((value, index) => (
        <span key={index} className="flex items-center">
          <span className="px-4 font-display text-heading font-black text-ink">
            {cardLabel(value)}
          </span>
          <span className="text-brassdeep" aria-hidden="true">
            ◆
          </span>
        </span>
      ))}
    </span>
  );
  return (
    <div className="pg-strip border-y-2 border-ink bg-parchment py-2.5" aria-hidden="true">
      <div className="pg-strip-track">
        {row(false)}
        {row(true)}
      </div>
    </div>
  );
}

export default function Home({
  onSession,
  initialMode = "create",
  initialRegister = false,
  initialCode = "",
}: HomeProps) {
  // Landing links promise a form: ?mode=join opens join, ?mode=register
  // opens create with the register form, ?code= prefills the room code.
  const [mode, setMode] = useState<Mode>(initialMode);
  const [showAbout, setShowAbout] = useState(false);
  const [authName, setAuthName] = useState("");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [showPassword, setShowPassword] = useState(false);
  const [hasAccount, setHasAccount] = useState(!initialRegister);
  const [roomName, setRoomName] = useState("");
  const [guestName, setGuestName] = useState("");
  const [roomCode, setRoomCode] = useState(initialCode);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  // Auth that already succeeded while room creation failed (B5). Keeping
  // it means a retry creates the room instead of re-registering an email
  // that now exists and locking the new host out.
  const [pendingAuth, setPendingAuth] = useState<{ token: string; name: string } | null>(null);
  const requestSeq = useRef(0);
  const headingRef = useRef<HTMLHeadingElement>(null);
  const firstRender = useRef(true);

  useEffect(() => {
    if (showAbout) {
      return; // About sets its own title and focus.
    }
    document.title = mode === "join" ? "Join a room · PointGoblin" : "Create a room · PointGoblin";
    if (firstRender.current) {
      firstRender.current = false;
      return;
    }
    headingRef.current?.focus();
  }, [mode, showAbout]);

  function fail(problem: unknown) {
    setError(problem instanceof ApiProblem ? problem.message : "Something went wrong. Try again.");
  }

  async function handleCreate(event: React.FormEvent) {
    event.preventDefault();
    if (busy) {
      return;
    }
    const cleanRoomName = roomName.trim();
    const cleanName = authName.trim();
    const cleanEmail = email.trim();
    if (!pendingAuth && !hasAccount && !cleanName) {
      setError("Enter your name. Spaces alone do not count.");
      return;
    }
    if (!cleanRoomName) {
      setError("Enter a room name. Spaces alone do not count.");
      return;
    }
    setError("");
    setBusy(true);
    const seq = ++requestSeq.current;
    try {
      let auth = pendingAuth;
      if (!auth) {
        const result = hasAccount
          ? await login(cleanEmail, password)
          : await register(cleanName, cleanEmail, password);
        auth = { token: result.access_token, name: result.name };
        // Keep the token before attempting the room, so a room failure
        // is resumable instead of a lockout (B5).
        if (seq === requestSeq.current) {
          setPendingAuth(auth);
        }
      }
      const created = await createRoom(auth.token, cleanRoomName);
      if (seq !== requestSeq.current) {
        return;
      }
      onSession({
        token: auth.token,
        name: auth.name,
        code: created.room.code,
        isHostAccount: true,
      });
    } catch (problem) {
      if (seq === requestSeq.current) {
        fail(problem);
      }
    } finally {
      if (seq === requestSeq.current) {
        setBusy(false);
      }
    }
  }

  async function handleJoin(event: React.FormEvent) {
    event.preventDefault();
    if (busy) {
      return;
    }
    const cleanGuestName = guestName.trim();
    const cleanCode = roomCode.replace(/[^A-Za-z0-9]/g, "").toUpperCase();
    if (!cleanGuestName) {
      setError("Enter your name. Spaces alone do not count.");
      return;
    }
    if (cleanCode.length !== 6) {
      setError("Room codes are six characters. Check the code and try again.");
      return;
    }
    setError("");
    setBusy(true);
    const seq = ++requestSeq.current;
    try {
      const joined = await joinRoom(cleanCode, cleanGuestName);
      if (seq !== requestSeq.current) {
        return;
      }
      onSession({
        token: joined.access_token,
        name: cleanGuestName,
        code: joined.room.code,
        isHostAccount: false,
      });
    } catch (problem) {
      if (seq === requestSeq.current) {
        fail(problem);
      }
    } finally {
      if (seq === requestSeq.current) {
        setBusy(false);
      }
    }
  }

  const inputClass =
    "pg-input min-h-11 w-full min-w-0 border-[1.5px] border-ink bg-paper px-3 py-2.5 text-body text-ink placeholder:text-inksoft disabled:opacity-60";
  const labelClass = "pg-kicker mb-1.5 block text-inksoft";
  const errorId = error ? "home-error" : undefined;

  return (
    <div className="mx-auto flex min-h-dvh w-full max-w-[min(100rem,100%)] flex-col px-[clamp(1rem,4vw,3rem)]">
      <a href="#main" className="pg-skip">
        Skip to main content
      </a>
      <header className="flex flex-wrap items-center justify-between gap-x-3 gap-y-1 border-b-2 border-ink py-3">
        <Logo />
        <button
          type="button"
          disabled={busy}
          onClick={() => {
            setShowAbout(!showAbout);
            setError("");
          }}
          className="pg-kicker min-h-11 min-w-0 px-2 text-right text-inksoft transition-colors hover:text-evergreen disabled:opacity-50"
        >
          {showAbout ? "Back to start" : "About planning poker"}
        </button>
      </header>

      {showAbout ? (
        <About onBack={() => setShowAbout(false)} />
      ) : (
        <>
          <main
            id="main"
            className="grid flex-1 items-start gap-[clamp(1.75rem,5vw,3.5rem)] py-[clamp(1.75rem,6vw,3.5rem)] lg:grid-cols-[minmax(0,1.05fr)_minmax(0,0.95fr)]"
          >
            <section className="pg-enter min-w-0">
              <p className="pg-kicker text-brassdeep">
                Real-time planning poker · FastAPI · WebSockets · Redis
              </p>
              <h1
                ref={headingRef}
                tabIndex={-1}
                className="mt-3 font-display text-display leading-[0.98] font-black break-words outline-none"
              >
                Votes stay hidden.
                <span className="block text-evergreen italic">Until the host reveals.</span>
              </h1>
              <p className="mt-5 max-w-md text-body leading-relaxed text-inksoft">
                A host opens a room and adds a story. Everyone picks a card in secret, the host
                reveals all the cards at once, and the results show every card, with the average and
                agreement score when numeric cards are in.
              </p>
              <div className="mt-8">
                {[
                  ["01", "Votes stay hidden, so the loudest voice cannot anchor the room."],
                  ["02", "Guests join with a six-character code. No account needed."],
                ].map(([num, text]) => (
                  <p
                    key={num}
                    className="flex items-baseline gap-4 border-t border-line py-3 text-body last:border-b"
                  >
                    <span className="font-display text-heading font-black text-brassdeep">
                      {num}
                    </span>
                    <span className="min-w-0">{text}</span>
                  </p>
                ))}
              </div>
              <div className="mt-8 hidden lg:block">
                <DeckStrip />
              </div>
            </section>

            <section
              className="pg-enter pg-print w-full min-w-0 bg-card p-[clamp(1rem,4vw,1.75rem)] md:mx-auto md:max-w-xl lg:mx-0 lg:max-w-none"
              aria-label="Start"
              aria-busy={busy}
            >
              <div
                className="grid grid-cols-2 gap-2.5"
                role="group"
                aria-label="Choose how to start"
              >
                <button
                  type="button"
                  disabled={busy}
                  aria-pressed={mode === "create"}
                  onClick={() => {
                    setMode("create");
                    setError("");
                  }}
                  className={`pg-btn min-h-11 border-[1.5px] border-ink px-3 py-2.5 font-display text-body font-bold break-words ${
                    mode === "create" ? "bg-ink text-paper" : "bg-paper text-ink hover:bg-parchment"
                  }`}
                >
                  Create a room
                </button>
                <button
                  type="button"
                  disabled={busy}
                  aria-pressed={mode === "join"}
                  onClick={() => {
                    setMode("join");
                    setError("");
                  }}
                  className={`pg-btn min-h-11 border-[1.5px] border-ink px-3 py-2.5 font-display text-body font-bold break-words ${
                    mode === "join" ? "bg-ink text-paper" : "bg-paper text-ink hover:bg-parchment"
                  }`}
                >
                  Join a room
                </button>
              </div>

              {error && (
                <p
                  id="home-error"
                  role="alert"
                  className="mt-4 border-[1.5px] border-clay bg-paper px-3 py-2 text-small font-semibold text-clay"
                >
                  {error}
                </p>
              )}

              {mode === "create" ? (
                <form onSubmit={handleCreate} className="mt-6">
                  {/* The whole form locks while a request is in flight (B8). */}
                  <fieldset disabled={busy} className="flex min-w-0 flex-col gap-4">
                    {pendingAuth ? (
                      <p
                        role="status"
                        className="border-[1.5px] border-evergreen bg-paper px-3 py-2 text-small font-semibold text-evergreen"
                      >
                        Your account is ready, {pendingAuth.name}. The room was not created yet. Fix
                        the room name if needed and press Create room again. You will not be asked
                        to register twice.
                      </p>
                    ) : (
                      <>
                        {!hasAccount && (
                          <div>
                            <label className={labelClass} htmlFor="auth-name">
                              Your name
                            </label>
                            <input
                              id="auth-name"
                              className={inputClass}
                              value={authName}
                              onChange={(event) => setAuthName(event.target.value)}
                              required
                              maxLength={80}
                              autoComplete="name"
                              aria-describedby={errorId}
                              aria-invalid={error ? true : undefined}
                              placeholder="Harriet Host"
                            />
                          </div>
                        )}
                        <div>
                          <label className={labelClass} htmlFor="auth-email">
                            Email
                          </label>
                          <input
                            id="auth-email"
                            type="email"
                            className={inputClass}
                            value={email}
                            onChange={(event) => setEmail(event.target.value)}
                            required
                            maxLength={254}
                            autoComplete="email"
                            inputMode="email"
                            autoCapitalize="none"
                            autoCorrect="off"
                            spellCheck={false}
                            aria-describedby={errorId}
                            aria-invalid={error ? true : undefined}
                            placeholder="you@company.com"
                          />
                        </div>
                        <div>
                          <label className={labelClass} htmlFor="auth-password">
                            Password
                          </label>
                          <div className="flex min-w-0 gap-2">
                            <input
                              id="auth-password"
                              type={showPassword ? "text" : "password"}
                              className={`${inputClass} flex-1`}
                              value={password}
                              onChange={(event) => setPassword(event.target.value)}
                              required
                              minLength={hasAccount ? 1 : 8}
                              autoComplete={hasAccount ? "current-password" : "new-password"}
                              aria-describedby={
                                hasAccount
                                  ? errorId
                                  : `password-hint${errorId ? ` ${errorId}` : ""}`
                              }
                              aria-invalid={error ? true : undefined}
                              placeholder={hasAccount ? "Your password" : "Choose a password"}
                            />
                            <button
                              type="button"
                              onClick={() => setShowPassword(!showPassword)}
                              aria-pressed={showPassword}
                              className="pg-btn pg-print-sm min-h-11 shrink-0 bg-paper px-3 py-2 text-small font-semibold text-ink hover:bg-parchment"
                            >
                              {showPassword ? "Hide" : "Show"}
                            </button>
                          </div>
                          {!hasAccount && (
                            <p id="password-hint" className="mt-1.5 text-small text-inksoft">
                              At least 8 characters.
                            </p>
                          )}
                        </div>
                      </>
                    )}
                    <div>
                      <label className={labelClass} htmlFor="room-name">
                        Room name
                      </label>
                      <input
                        id="room-name"
                        className={inputClass}
                        value={roomName}
                        onChange={(event) => setRoomName(event.target.value)}
                        required
                        maxLength={120}
                        autoComplete="off"
                        aria-describedby={errorId}
                        aria-invalid={error ? true : undefined}
                        placeholder="Sprint 24 planning"
                      />
                    </div>
                    <button
                      type="submit"
                      className="pg-btn pg-print-sm mt-1 min-h-11 bg-evergreen px-4 py-3 font-display text-body font-bold text-paper hover:bg-felt"
                    >
                      {busy ? "Opening your room..." : "Create room"}
                    </button>
                    {pendingAuth ? (
                      <button
                        type="button"
                        onClick={() => {
                          setPendingAuth(null);
                          setPassword("");
                          setError("");
                        }}
                        className="min-h-11 px-2 py-2.5 text-small font-semibold text-inksoft underline underline-offset-4 hover:text-evergreen"
                      >
                        Use a different account instead
                      </button>
                    ) : (
                      <button
                        type="button"
                        onClick={() => {
                          setHasAccount(!hasAccount);
                          setError("");
                        }}
                        className="min-h-11 px-2 py-2.5 text-small font-semibold text-inksoft underline underline-offset-4 hover:text-evergreen"
                      >
                        {hasAccount
                          ? "New here? Create a host account instead."
                          : "Already have an account? Sign in instead."}
                      </button>
                    )}
                  </fieldset>
                </form>
              ) : (
                <form onSubmit={handleJoin} className="mt-6">
                  <fieldset disabled={busy} className="flex min-w-0 flex-col gap-4">
                    <div>
                      <label className={labelClass} htmlFor="guest-name">
                        Your name
                      </label>
                      <input
                        id="guest-name"
                        className={inputClass}
                        value={guestName}
                        onChange={(event) => setGuestName(event.target.value)}
                        required
                        maxLength={80}
                        autoComplete="name"
                        aria-describedby={errorId}
                        aria-invalid={error ? true : undefined}
                        placeholder="Gus Guest"
                      />
                    </div>
                    <div>
                      <label className={labelClass} htmlFor="room-code">
                        Room code
                      </label>
                      <input
                        id="room-code"
                        className={`${inputClass} font-mono text-heading font-bold tracking-[0.3em] uppercase`}
                        value={roomCode}
                        onChange={(event) =>
                          setRoomCode(
                            event.target.value
                              .replace(/[^A-Za-z0-9]/g, "")
                              .toUpperCase()
                              .slice(0, 6),
                          )
                        }
                        required
                        minLength={6}
                        maxLength={6}
                        autoComplete="off"
                        autoCapitalize="characters"
                        autoCorrect="off"
                        spellCheck={false}
                        inputMode="text"
                        aria-describedby={`room-code-hint${errorId ? ` ${errorId}` : ""}`}
                        aria-invalid={error ? true : undefined}
                        placeholder="ABC123"
                      />
                      <p id="room-code-hint" className="mt-1.5 text-small text-inksoft">
                        Six characters, letters and numbers. Spaces and symbols are removed as you
                        type or paste.
                      </p>
                    </div>
                    <button
                      type="submit"
                      className="pg-btn pg-print-sm mt-1 min-h-11 bg-evergreen px-4 py-3 font-display text-body font-bold text-paper hover:bg-felt"
                    >
                      {busy ? "Joining..." : "Join room"}
                    </button>
                    <p className="text-small text-inksoft">
                      Ask the host for the code or the invite link. The code is the six characters
                      at the top of their room.
                    </p>
                  </fieldset>
                </form>
              )}
            </section>
          </main>

          <div className="pb-8 lg:hidden">
            <DeckStrip />
          </div>
        </>
      )}

      <footer className="flex flex-wrap items-center justify-between gap-2 border-t border-line py-5 text-small text-inksoft">
        <span>PointGoblin is a real-time planning poker app and a backend portfolio project.</span>
      </footer>
    </div>
  );
}

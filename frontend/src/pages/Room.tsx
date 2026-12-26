import { useCallback, useEffect, useRef, useState } from "react";

import { ApiProblem, getWsTicket, socketUrl } from "../api";
import GithubIcon from "../components/GithubIcon";
import Logo from "../components/Logo";
import { PresenceList, ResultsPanel, RoomSkeleton, StoryQueue } from "../components/RoomParts";
import { cardLabel } from "../deck";
import { disambiguatedNames, initialOf } from "../display";
import { parseSocketMessage } from "../socketMessage";
import type { RoomState, Session } from "../types";

interface RoomProps {
  session: Session;
  onLeave: () => void;
}

type ConnectionStatus = "connecting" | "live" | "reconnecting" | "failed";
type NoticeKind = "info" | "success" | "error";
interface Notice {
  id: number;
  kind: NoticeKind;
  text: string;
  persistent: boolean;
}

type PendingKind = "vote" | "add_story" | "reset" | "reveal" | "activate_story";
interface PendingAction {
  kind: PendingKind;
  at: number;
  value?: string;
  previousVote?: string | null;
  title?: string;
  storyId?: string;
}

const MAX_FAILURES_IN_WINDOW = 8;
const FAILURE_WINDOW_MS = 2 * 60 * 1000;
const PENDING_TIMEOUT_MS = 10_000;
const HEARTBEAT_MS = 15_000;
const HEARTBEAT_TIMEOUT_MS = 40_000;
const CONFIRM_ARM_MS = 8_000;

function voteStorageKey(code: string): string {
  return `pointgoblin.vote.${code}`;
}

function loadStoredVote(code: string): { storyId: string; value: string } | null {
  try {
    const raw = window.sessionStorage.getItem(voteStorageKey(code));
    if (!raw) {
      return null;
    }
    const parsed: unknown = JSON.parse(raw);
    const candidate = parsed as { storyId?: unknown; value?: unknown } | null;
    if (typeof candidate?.storyId === "string" && typeof candidate?.value === "string") {
      return { storyId: candidate.storyId, value: candidate.value };
    }
    return null;
  } catch {
    return null;
  }
}

function storeVote(code: string, vote: { storyId: string; value: string } | null) {
  try {
    if (vote) {
      window.sessionStorage.setItem(voteStorageKey(code), JSON.stringify(vote));
    } else {
      window.sessionStorage.removeItem(voteStorageKey(code));
    }
  } catch {
    // Storage unavailable; the in-memory vote still works for this page.
  }
}

export default function Room({ session, onLeave }: RoomProps) {
  const [state, setState] = useState<RoomState | null>(null);
  const [myId, setMyId] = useState<string | null>(null);
  const myIdRef = useRef<string | null>(null);
  const [isHost, setIsHost] = useState(session.isHostAccount);
  const storedVoteRef = useRef(loadStoredVote(session.code));
  const [myVote, setMyVote] = useState<string | null>(storedVoteRef.current?.value ?? null);
  const myVoteRef = useRef(myVote);
  const [pendingVote, setPendingVote] = useState<string | null>(null);
  const [storyTitle, setStoryTitle] = useState("");
  const [connectionStatus, setConnectionStatus] = useState<ConnectionStatus>("connecting");
  const [notice, setNotice] = useState<Notice | null>(null);
  const noticeSeq = useRef(0);
  const [confirmReset, setConfirmReset] = useState(false);
  const [confirmReveal, setConfirmReveal] = useState(false);
  const [confirmStoryId, setConfirmStoryId] = useState<string | null>(null);
  const [confirmLeave, setConfirmLeave] = useState(false);
  const [retryNonce, setRetryNonce] = useState(0);
  const socketRef = useRef<WebSocket | null>(null);
  const pendingRef = useRef<Map<PendingKind, PendingAction>>(new Map());
  const stateRef = useRef<RoomState | null>(null);
  const headingRef = useRef<HTMLHeadingElement>(null);
  const stayButtonRef = useRef<HTMLButtonElement>(null);
  const focusedRoomRef = useRef(false);

  const showNotice = useCallback((kind: NoticeKind, text: string, persistent = false) => {
    noticeSeq.current += 1;
    setNotice({ id: noticeSeq.current, kind, text, persistent });
  }, []);

  const setConfirmedVote = useCallback(
    (value: string | null, storyId: string | null) => {
      myVoteRef.current = value;
      setMyVote(value);
      if (value && storyId) {
        storedVoteRef.current = { storyId, value };
        storeVote(session.code, storedVoteRef.current);
      } else if (!value) {
        storedVoteRef.current = null;
        storeVote(session.code, null);
      }
    },
    [session.code],
  );

  const clearPending = useCallback((kind: PendingKind) => {
    pendingRef.current.delete(kind);
    if (kind === "vote") {
      setPendingVote(null);
    }
  }, []);

  // Roll back the optimistic half of an action the server refused or
  // never confirmed, so the screen never claims something that did not
  // land (B1).
  const rollbackPending = useCallback(
    (pending: PendingAction) => {
      clearPending(pending.kind);
      if (pending.kind === "vote" || pending.kind === "reset") {
        const storyId = stateRef.current?.round?.story_id ?? null;
        setConfirmedVote(pending.previousVote ?? null, storyId);
      }
      if (pending.kind === "add_story" && pending.title) {
        setStoryTitle((current) => (current.trim() ? current : (pending.title ?? current)));
      }
    },
    [clearPending, setConfirmedVote],
  );

  useEffect(() => {
    if (!notice || notice.persistent) {
      return;
    }
    // Keyed on the notice id, so repeating the same text restarts the
    // timer instead of vanishing early (B11).
    const timer = window.setTimeout(() => setNotice(null), 6000);
    return () => window.clearTimeout(timer);
  }, [notice]);

  useEffect(() => {
    if (!confirmReset && !confirmReveal && !confirmStoryId) {
      return;
    }
    const timer = window.setTimeout(() => {
      setConfirmReset(false);
      setConfirmReveal(false);
      setConfirmStoryId(null);
    }, CONFIRM_ARM_MS);
    return () => window.clearTimeout(timer);
  }, [confirmReset, confirmReveal, confirmStoryId]);

  // Pending actions that are never echoed back are reported and rolled
  // back instead of being shown as done forever (B1).
  useEffect(() => {
    const timer = window.setInterval(() => {
      const now = Date.now();
      for (const pending of [...pendingRef.current.values()]) {
        if (now - pending.at > PENDING_TIMEOUT_MS) {
          rollbackPending(pending);
          showNotice(
            "error",
            "That action was not confirmed by the server, so it may not have landed. Check the room and try again.",
          );
        }
      }
    }, 1000);
    return () => window.clearInterval(timer);
  }, [rollbackPending, showNotice]);

  useEffect(() => {
    if (confirmLeave) {
      stayButtonRef.current?.focus();
    }
  }, [confirmLeave]);

  useEffect(() => {
    document.title = state
      ? `${state.room.name} · PointGoblin room ${state.room.code}`
      : `Room ${session.code} · PointGoblin`;
    if (state && !focusedRoomRef.current) {
      focusedRoomRef.current = true;
      headingRef.current?.focus();
    }
  }, [state, session.code]);

  useEffect(() => {
    let cancelled = false;
    let generation = 0;
    let attempts = 0;
    let failures: number[] = [];
    let reconnectTimer: number | undefined;
    let stableTimer: number | undefined;
    let heartbeatTimer: number | undefined;
    let lastInboundAt = Date.now();
    const fatalCodes: Record<number, string> = {
      4401: "Your session has expired. Leave the room and join again.",
      4403: "That session belongs to a different room. Leave the room and join again.",
      4404: "That room no longer exists. Leave the room and check the code.",
    };

    function clearTimers() {
      if (reconnectTimer !== undefined) window.clearTimeout(reconnectTimer);
      if (stableTimer !== undefined) window.clearTimeout(stableTimer);
      if (heartbeatTimer !== undefined) window.clearInterval(heartbeatTimer);
      reconnectTimer = undefined;
      stableTimer = undefined;
      heartbeatTimer = undefined;
    }

    function failFatally(text: string) {
      clearTimers();
      setConnectionStatus("failed");
      showNotice("error", text, true);
    }

    function scheduleReconnect(reason: string) {
      if (cancelled) {
        return;
      }
      const now = Date.now();
      failures = failures.filter((at) => now - at < FAILURE_WINDOW_MS);
      failures.push(now);
      attempts += 1;
      if (failures.length > MAX_FAILURES_IN_WINDOW) {
        failFatally(
          "The connection keeps dropping, so automatic retries have stopped. Use Retry connection, or leave and rejoin.",
        );
        return;
      }
      setConnectionStatus("reconnecting");
      showNotice("error", reason, true);
      // Exponential backoff with jitter, capped, so a room full of
      // clients does not retry in sync (B3).
      const base = Math.min(1000 * 2 ** (attempts - 1), 15_000);
      const delay = base / 2 + Math.random() * (base / 2);
      reconnectTimer = window.setTimeout(() => {
        void connect();
      }, delay);
    }

    function reconcile(next: RoomState) {
      stateRef.current = next;
      setState(next);
      const round = next.round;
      const me = myIdRef.current;
      const pendingVoteAction = pendingRef.current.get("vote");

      if (!round) {
        clearPending("vote");
        clearPending("reset");
        clearPending("reveal");
        setConfirmedVote(null, null);
        return;
      }

      // Story switched: any vote or pending action from the old round
      // is stale (B10).
      if (storedVoteRef.current && storedVoteRef.current.storyId !== round.story_id) {
        setConfirmedVote(null, null);
      }
      if (pendingVoteAction?.storyId && pendingVoteAction.storyId !== round.story_id) {
        clearPending("vote");
      }

      const myResult = round.results?.votes.find((vote) => me !== null && vote.id === me);
      if (myResult) {
        // The reveal is authoritative for my own card, including after
        // a refresh (B10).
        clearPending("vote");
        setConfirmedVote(myResult.value, round.story_id);
      } else if (me !== null && round.voted.includes(me)) {
        if (pendingVoteAction?.value) {
          clearPending("vote");
          setConfirmedVote(pendingVoteAction.value, round.story_id);
        } else if (storedVoteRef.current?.storyId === round.story_id) {
          setConfirmedVote(storedVoteRef.current.value, round.story_id);
        }
      } else if (me !== null && !round.voted.includes(me)) {
        if (!pendingRef.current.has("vote")) {
          setConfirmedVote(null, null);
        }
      } else if (storedVoteRef.current?.storyId === round.story_id) {
        // Identity message has not arrived yet; keep the restored vote
        // until the server confirms who I am.
        setConfirmedVote(storedVoteRef.current.value, round.story_id);
      }

      const pendingReset = pendingRef.current.get("reset");
      if (pendingReset && (round.vote_count === 0 || (me !== null && !round.voted.includes(me)))) {
        clearPending("reset");
        setConfirmedVote(null, null);
      }
      if (round.revealed) {
        clearPending("reveal");
      }
      const pendingActivate = pendingRef.current.get("activate_story");
      if (pendingActivate?.storyId === round.story_id) {
        clearPending("activate_story");
      }
      const pendingStory = pendingRef.current.get("add_story");
      if (pendingStory?.title && next.stories.some((story) => story.title === pendingStory.title)) {
        clearPending("add_story");
      }
    }

    async function connect() {
      if (cancelled) {
        return;
      }
      generation += 1;
      const myGeneration = generation;
      setConnectionStatus(attempts === 0 ? "connecting" : "reconnecting");

      // Short-lived ticket over HTTPS. The session token never goes in
      // the socket URL, and there is no token-in-URL fallback (H7/B19).
      let ticket: string;
      try {
        ticket = await getWsTicket(session.token, session.code);
      } catch (problem) {
        if (cancelled || myGeneration !== generation) {
          return;
        }
        if (problem instanceof ApiProblem && [401, 403, 404].includes(problem.status)) {
          failFatally(
            "Your saved session was refused by the server. Leave the room and join again.",
          );
          return;
        }
        scheduleReconnect(
          "Could not get a connection ticket from the server. Retrying. Your session token was not sent in the socket address.",
        );
        return;
      }
      if (cancelled || myGeneration !== generation) {
        return;
      }

      let socket: WebSocket;
      try {
        socket = new WebSocket(socketUrl(session.code, ticket));
      } catch {
        scheduleReconnect("The room connection could not be opened. Retrying.");
        return;
      }
      socketRef.current = socket;
      lastInboundAt = Date.now();
      let sawState = false;

      socket.onopen = () => {
        if (cancelled || myGeneration !== generation) {
          return;
        }
        lastInboundAt = Date.now();
        // Not "Live" yet: only a state message proves the room is
        // really there, and only a stable connection resets backoff.
        heartbeatTimer = window.setInterval(() => {
          if (socket.readyState !== WebSocket.OPEN) {
            return;
          }
          if (Date.now() - lastInboundAt > HEARTBEAT_TIMEOUT_MS) {
            // Half-open connection: the pill must not keep saying
            // Live (B1). Closing triggers the reconnect path.
            setConnectionStatus("reconnecting");
            showNotice("error", "The connection went quiet. Reconnecting.", true);
            socket.close();
            return;
          }
          try {
            socket.send(JSON.stringify({ action: "ping" }));
          } catch {
            socket.close();
          }
        }, HEARTBEAT_MS);
      };

      socket.onmessage = (event: MessageEvent) => {
        if (cancelled || myGeneration !== generation) {
          return;
        }
        lastInboundAt = Date.now();
        const message = parseSocketMessage(event.data);
        if (!message) {
          // Malformed or unknown frames are ignored, never rendered.
          return;
        }
        if (message.type === "pong") {
          return;
        }
        if (message.type === "ack") {
          const kind = message.action as PendingKind | undefined;
          if (kind && pendingRef.current.has(kind)) {
            const pending = pendingRef.current.get(kind);
            clearPending(kind);
            if (kind === "vote" && pending?.value) {
              setConfirmedVote(pending.value, stateRef.current?.round?.story_id ?? null);
            }
            if (kind === "reset") {
              setConfirmedVote(null, null);
            }
          }
          return;
        }
        if (message.type === "you") {
          myIdRef.current = message.id;
          setMyId(message.id);
          setIsHost(message.is_host);
          if (typeof message.my_vote === "string" && message.my_vote) {
            setConfirmedVote(
              message.my_vote,
              message.story_id ?? stateRef.current?.round?.story_id ?? null,
            );
          }
          return;
        }
        if (message.type === "error") {
          // A ping to a server without ping support answers with an
          // unknown-action error. That still proves liveness; do not
          // show it to the user.
          if (/unknown action/i.test(message.message) || message.code === "unknown_action") {
            return;
          }
          const pending = [...pendingRef.current.values()].sort((a, b) => b.at - a.at)[0];
          if (pending) {
            rollbackPending(pending);
          }
          showNotice("error", message.message);
          return;
        }
        // state
        if (!sawState) {
          sawState = true;
          setConnectionStatus("live");
          setNotice((current) => (current?.persistent ? null : current));
          // Backoff only resets after the socket stays up with real
          // state for a few seconds, so an accept-then-close loop
          // cannot restart at one second forever (B3).
          stableTimer = window.setTimeout(() => {
            attempts = 0;
            failures = [];
          }, 5000);
        } else {
          setConnectionStatus("live");
        }
        reconcile(message);
      };

      socket.onclose = (event: CloseEvent) => {
        if (heartbeatTimer !== undefined) {
          window.clearInterval(heartbeatTimer);
          heartbeatTimer = undefined;
        }
        if (stableTimer !== undefined) {
          window.clearTimeout(stableTimer);
          stableTimer = undefined;
        }
        if (cancelled || myGeneration !== generation) {
          return;
        }
        if (socketRef.current === socket) {
          socketRef.current = null;
        }
        if (event.code in fatalCodes) {
          failFatally(fatalCodes[event.code]);
          return;
        }
        scheduleReconnect("Connection lost. Reconnecting. Actions are paused until it is back.");
      };

      socket.onerror = () => {
        // onclose follows and owns the retry decision.
      };
    }

    void connect();
    return () => {
      cancelled = true;
      generation += 1;
      clearTimers();
      socketRef.current?.close();
      socketRef.current = null;
    };
    // retryNonce is the manual Retry button: a fresh effect run resets
    // the attempt budget without destroying the stored session (B3).
  }, [
    session.code,
    session.token,
    retryNonce,
    clearPending,
    rollbackPending,
    setConfirmedVote,
    showNotice,
  ]);

  const live = connectionStatus === "live";

  function send(payload: Record<string, string>, pending?: PendingAction): boolean {
    const socket = socketRef.current;
    if (!live || !socket || socket.readyState !== WebSocket.OPEN) {
      showNotice("error", "You are not connected right now. That action was not sent.");
      return false;
    }
    try {
      socket.send(JSON.stringify(payload));
    } catch {
      showNotice("error", "You are not connected right now. That action was not sent.");
      return false;
    }
    if (pending) {
      pendingRef.current.set(pending.kind, pending);
    }
    return true;
  }

  function handleVote(value: string) {
    const storyId = state?.round?.story_id ?? null;
    const sent = send(
      { action: "vote", value },
      {
        kind: "vote",
        at: Date.now(),
        value,
        previousVote: myVoteRef.current,
        storyId: storyId ?? undefined,
      },
    );
    if (sent) {
      // Pending, not confirmed: the card only counts once the server
      // echoes my id in the voted list, sends an ack, or reveals (B1).
      setPendingVote(value);
    }
  }

  function handleAddStory(event: React.FormEvent) {
    event.preventDefault();
    const title = storyTitle.trim();
    if (!title) {
      showNotice("error", "Write a story title first. Spaces alone do not count.");
      return;
    }
    if (send({ action: "add_story", title }, { kind: "add_story", at: Date.now(), title })) {
      setStoryTitle("");
    }
  }

  function handleReveal() {
    if (!state?.round) {
      return;
    }
    const voted = Math.min(state.round.vote_count, state.participants.length);
    const total = state.participants.length;
    if (voted < total && !confirmReveal) {
      setConfirmReveal(true);
      showNotice(
        "info",
        `Only ${voted} of ${total} people have voted. Reveal ends the secrecy for this round. Press Confirm reveal to go ahead.`,
      );
      return;
    }
    setConfirmReveal(false);
    send({ action: "reveal" }, { kind: "reveal", at: Date.now() });
  }

  function handleReset() {
    if (!confirmReset) {
      setConfirmReset(true);
      showNotice(
        "info",
        "Reset deletes every vote cast in this round. Press Confirm reset to go ahead.",
      );
      return;
    }
    setConfirmReset(false);
    // My vote is only cleared once the server echoes the empty round.
    send({ action: "reset" }, { kind: "reset", at: Date.now(), previousVote: myVoteRef.current });
  }

  function handleActivate(storyId: string) {
    const round = state?.round;
    const roundBusy = Boolean(round && (round.vote_count > 0 || round.revealed));
    if (roundBusy && confirmStoryId !== storyId) {
      setConfirmStoryId(storyId);
      showNotice(
        "info",
        "Switching stories replaces the current round, including its votes. Press Confirm switch on that story to go ahead.",
      );
      return;
    }
    setConfirmStoryId(null);
    send(
      { action: "activate_story", story_id: storyId },
      { kind: "activate_story", at: Date.now(), storyId },
    );
  }

  async function copyText(text: string, success: string) {
    try {
      await navigator.clipboard.writeText(text);
      showNotice("success", success);
    } catch {
      showNotice("error", "Copy failed. Read the code out to your team instead.");
    }
  }

  const activeStory = state?.stories.find(
    (story) => story.status === "active" || story.status === "revealed",
  );
  const seatLabels = state ? disambiguatedNames(state.participants) : new Map<string, string>();
  const voteCount = state?.round ? Math.min(state.round.vote_count, state.participants.length) : 0;
  const displayedVote = pendingVote ?? myVote;

  const noticeStyles: Record<NoticeKind, string> = {
    info: "border-ink bg-parchment text-ink",
    success: "border-evergreen bg-card text-evergreen",
    error: "border-clay bg-card text-clay",
  };

  return (
    <div className="mx-auto flex min-h-dvh w-full max-w-[min(110rem,100%)] flex-col px-[clamp(1rem,4vw,3rem)]">
      <a href="#main" className="pg-skip">
        Skip to main content
      </a>
      <header className="flex flex-wrap items-center justify-between gap-3 border-b-2 border-ink py-3">
        <Logo />
        <div className="flex flex-wrap items-center gap-2.5">
          <span
            className="flex min-h-11 items-center gap-2 border-[1.5px] border-ink bg-card px-2.5 py-1.5"
            role="status"
            aria-label={`Connection status: ${connectionStatus}`}
          >
            <span
              className={`h-2 w-2 shrink-0 rounded-full ${live ? "bg-evergreen" : "bg-clay"}`}
              aria-hidden="true"
            />
            <span className="pg-kicker">
              {connectionStatus === "live" && "Live"}
              {connectionStatus === "connecting" && "Connecting"}
              {connectionStatus === "reconnecting" && "Reconnecting"}
              {connectionStatus === "failed" && "Connection failed"}
            </span>
          </span>
          {connectionStatus === "failed" && (
            <button
              type="button"
              onClick={() => setRetryNonce((value) => value + 1)}
              className="pg-btn pg-print-sm min-h-11 bg-evergreen px-3 py-2 text-small font-semibold text-paper hover:bg-felt"
            >
              Retry connection
            </button>
          )}
          <button
            type="button"
            onClick={() => setConfirmLeave(true)}
            className="pg-btn pg-print-sm min-h-11 bg-paper px-3 py-2 text-small font-semibold text-ink hover:bg-parchment"
          >
            Leave room
          </button>
        </div>
      </header>

      {confirmLeave && (
        <section
          role="alertdialog"
          aria-labelledby="leave-title"
          aria-describedby="leave-text"
          className="pg-print mt-4 bg-card p-[clamp(1rem,4vw,1.5rem)]"
        >
          <h2 id="leave-title" className="font-display text-heading font-bold">
            Leave this room?
          </h2>
          <p id="leave-text" className="mt-1.5 max-w-prose text-body text-inksoft">
            {session.isHostAccount
              ? "Leaving forgets this tab's saved session. To host again you will sign in and open a room; joining with the code only makes you a guest in this room."
              : "Leaving forgets this tab's saved identity. If you rejoin with the code you will be a new guest, and any card you already played stays under the old name."}
          </p>
          <div className="mt-3 flex flex-wrap gap-2.5">
            <button
              type="button"
              onClick={() => {
                storeVote(session.code, null);
                onLeave();
              }}
              className="pg-btn pg-print-sm min-h-11 bg-clay px-4 py-2.5 font-semibold text-paper"
            >
              Yes, leave room
            </button>
            <button
              type="button"
              ref={stayButtonRef}
              onClick={() => setConfirmLeave(false)}
              className="pg-btn pg-print-sm min-h-11 bg-paper px-4 py-2.5 font-semibold text-ink hover:bg-parchment"
            >
              Stay in the room
            </button>
          </div>
        </section>
      )}

      {state === null && connectionStatus === "failed" ? (
        <main id="main" className="flex flex-1 flex-col items-start gap-3 py-10">
          <h1 className="font-display text-title font-bold break-words">The connection failed</h1>
          <p role="alert" className="max-w-md text-body text-inksoft">
            {notice?.text || "The room could not be reached."}
          </p>
          <div className="flex flex-wrap gap-2.5">
            <button
              type="button"
              onClick={() => setRetryNonce((value) => value + 1)}
              className="pg-btn pg-print-sm min-h-11 bg-evergreen px-4 py-2.5 font-semibold text-paper hover:bg-felt"
            >
              Retry connection
            </button>
            <button
              type="button"
              onClick={() => setConfirmLeave(true)}
              className="pg-btn pg-print-sm min-h-11 bg-ink px-4 py-2.5 font-semibold text-paper"
            >
              Leave room
            </button>
          </div>
        </main>
      ) : state === null ? (
        <main id="main" className="flex-1 pt-6">
          <RoomSkeleton />
          {notice && (
            <p role="alert" className="mt-4 text-small font-semibold text-clay">
              {notice.text}
            </p>
          )}
        </main>
      ) : (
        <main id="main" className="pg-enter flex flex-1 flex-col gap-5 py-6">
          <section className="flex flex-wrap items-end justify-between gap-4">
            <div className="min-w-0 flex-1 basis-64">
              <p className="pg-kicker text-brassdeep">Planning poker room</p>
              <h1
                ref={headingRef}
                tabIndex={-1}
                className="mt-1 font-display text-[clamp(1.8rem,6vw,2.75rem)] leading-tight font-black break-words outline-none"
              >
                {state.room.name}
              </h1>
              <p className="mt-1.5 text-small text-inksoft break-words">
                Hosted by {state.room.host_name ?? "your host"} · You are {session.name}
                {isHost ? " (host)" : ""}
              </p>
            </div>
            <div className="flex flex-wrap gap-2.5">
              <button
                type="button"
                onClick={() => void copyText(state.room.code, "Room code copied.")}
                className="pg-btn pg-print-sm min-h-11 bg-ink px-4 py-2.5 text-left text-paper"
                aria-label="Copy room code"
              >
                <span className="pg-kicker block text-paper/80">Room code</span>
                <span className="block font-mono text-heading font-bold tracking-[0.3em]">
                  {state.room.code}
                </span>
              </button>
              <button
                type="button"
                onClick={() =>
                  void copyText(
                    `${window.location.origin}${window.location.pathname}?mode=join&code=${encodeURIComponent(state.room.code)}`,
                    "Invite link copied. Guests open it and land on the join form with the code filled in.",
                  )
                }
                className="pg-btn pg-print-sm min-h-11 bg-paper px-4 py-2.5 font-semibold text-ink hover:bg-parchment"
              >
                Copy invite link
              </button>
            </div>
          </section>

          {notice && (
            <div
              role={notice.kind === "error" ? "alert" : "status"}
              className={`flex flex-wrap items-center justify-between gap-2 border-[1.5px] px-3 py-2 text-small font-semibold ${noticeStyles[notice.kind]}`}
            >
              <span className="min-w-0 break-words">{notice.text}</span>
              <button
                type="button"
                onClick={() => setNotice(null)}
                aria-label="Dismiss message"
                className="min-h-11 min-w-11 shrink-0 px-2 font-bold"
              >
                ×
              </button>
            </div>
          )}

          {!live && (
            <p role="status" className="text-small font-semibold text-clay">
              {connectionStatus === "failed"
                ? "Connection failed. Voting and host controls are paused. Use Retry connection above."
                : "Not live right now. Voting and host controls are paused until the connection is back."}
            </p>
          )}

          {/*
            Fluid room grid. Phone: voting deck first, then people and
            stories. Tablet (md): deck full width, people and stories
            side by side. Desktop (lg+): sidebar left, deck right, both
            minmax so nothing overflows up to ultrawide.
          */}
          <div className="grid grid-cols-1 items-start gap-5 md:grid-cols-2 lg:grid-cols-[minmax(17rem,22rem)_minmax(0,1fr)] xl:grid-cols-[minmax(19rem,24rem)_minmax(0,1fr)]">
            <div className="flex min-w-0 flex-col gap-5 md:col-span-2 lg:col-span-1 lg:col-start-2 lg:row-start-1">
              <section
                aria-label="Voting"
                className="pg-print pg-on-dark min-w-0 bg-felt p-[clamp(1rem,4vw,1.75rem)] text-paper"
              >
                {activeStory ? (
                  <>
                    <div className="flex flex-wrap items-start justify-between gap-3">
                      <div className="min-w-0 flex-1 basis-56">
                        <p className="pg-kicker text-brass">Now voting on</p>
                        <h2 className="mt-1.5 font-display text-title leading-snug font-bold break-words">
                          {activeStory.title}
                        </h2>
                      </div>
                      <p className="pg-kicker pt-1 text-paper/80">
                        {state.round?.revealed
                          ? "Cards face up"
                          : `${voteCount} of ${state.participants.length} cards in`}
                      </p>
                    </div>
                    <p className="mt-2 max-w-prose text-small text-paper/85">
                      {state.round?.revealed
                        ? "Talk it through, then reset the round or move to the next story."
                        : "Pick a card. It stays face down until the host calls the reveal."}
                      {pendingVote &&
                        ` Your ${cardLabel(pendingVote)} card is sending and is not counted until the server confirms it.`}
                      {!pendingVote &&
                        myVote &&
                        !state.round?.revealed &&
                        ` Your card is ${cardLabel(myVote)}. Pick another card to change it.`}
                    </p>

                    {/* Seat chips repeat the presence list visually, so
                        assistive tech reads the list once (B14). */}
                    <ul className="mt-5 flex flex-wrap gap-2" aria-hidden="true">
                      {state.participants.map((person) => {
                        const hasVoted = (state.round?.voted ?? []).includes(person.id);
                        const isMe = myId !== null && person.id === myId;
                        const label = seatLabels.get(person.id) ?? person.name;
                        return (
                          <li
                            key={person.id}
                            className="pg-pop flex max-w-full items-center gap-2 rounded-full border border-paper/35 py-1 pr-3 pl-1"
                            title={label}
                          >
                            <span
                              className={`flex h-6 w-6 shrink-0 items-center justify-center rounded-full text-[0.7rem] font-bold ${
                                person.is_host ? "bg-brass text-ink" : "bg-paper text-ink"
                              }`}
                            >
                              {initialOf(person.name)}
                            </span>
                            <span className="min-w-0 text-small break-words">
                              {label}
                              {isMe ? " (You)" : ""}
                            </span>
                            <span
                              className={`inline-block h-4 w-2.5 shrink-0 rounded-[2px] border ${
                                hasVoted
                                  ? "border-brass bg-brass"
                                  : "border-paper/50 bg-transparent"
                              }`}
                            />
                          </li>
                        );
                      })}
                    </ul>

                    <div
                      className="mx-auto mt-6 grid w-full max-w-[44rem] grid-cols-5 gap-[clamp(0.375rem,2vw,0.875rem)] pt-2"
                      role="group"
                      aria-label="Pick your card"
                    >
                      {state.deck.map((value, index) => {
                        const selected = displayedVote === value;
                        const isPending = pendingVote === value;
                        const faceUp = state.round?.revealed ?? false;
                        const tilt = (index < 5 ? index - 2 : 7 - index) * 1.1;
                        const spoken =
                          value === "?"
                            ? "Vote question mark, needs more detail"
                            : value === "pass"
                              ? "Vote Pass, sit this story out"
                              : `Vote ${value} points`;
                        return (
                          <button
                            key={value}
                            type="button"
                            disabled={faceUp || !live}
                            onClick={() => handleVote(value)}
                            aria-pressed={selected}
                            aria-label={`${spoken}${isPending ? ", sending, not confirmed yet" : selected ? ", your current card" : ""}`}
                            style={{ "--tilt": `${tilt}deg` } as React.CSSProperties}
                            className={`pg-deck-card flex aspect-[3/4] min-h-11 min-w-11 items-center justify-center overflow-hidden rounded-lg border-2 px-0.5 font-display font-black ${
                              value === "pass"
                                ? "text-[clamp(0.8rem,3.5vw,1.15rem)]"
                                : "text-[clamp(1.2rem,5vw,2.2rem)]"
                            } ${
                              selected
                                ? "border-brass bg-brass text-ink"
                                : "border-ink bg-card text-ink hover:bg-parchment"
                            } ${isPending ? "border-dashed opacity-80" : ""} ${
                              faceUp || !live ? "opacity-60" : ""
                            }`}
                          >
                            {cardLabel(value)}
                          </button>
                        );
                      })}
                    </div>
                    {isHost && (
                      <div className="mt-6 flex flex-wrap gap-2.5 border-t border-paper/25 pt-5">
                        <button
                          type="button"
                          disabled={!live || state.round?.revealed || voteCount === 0}
                          onClick={handleReveal}
                          className={`pg-btn min-h-11 border-[1.5px] border-ink px-5 py-2.5 font-bold ${
                            confirmReveal
                              ? "bg-clay text-paper"
                              : "bg-brass text-ink hover:bg-paper"
                          }`}
                        >
                          {confirmReveal
                            ? `Confirm reveal (${voteCount} of ${state.participants.length} voted)`
                            : "Reveal cards"}
                        </button>
                        <button
                          type="button"
                          disabled={!live}
                          onClick={handleReset}
                          className={`pg-btn min-h-11 border-[1.5px] px-4 py-2.5 font-semibold ${
                            confirmReset
                              ? "border-clay bg-clay text-paper"
                              : "border-paper/60 text-paper hover:bg-paper/10"
                          }`}
                        >
                          {confirmReset ? "Confirm reset" : "Reset round"}
                        </button>
                      </div>
                    )}
                  </>
                ) : (
                  <div className="py-8 text-center">
                    <p className="pg-kicker text-brass">The table is set</p>
                    <h2 className="mt-2 font-display text-title font-bold">No story is live yet</h2>
                    <p className="mx-auto mt-2 max-w-sm text-body text-paper/85">
                      {isHost
                        ? "Add the first story below and voting opens at once. Later stories wait in the queue until you start them."
                        : "The host is preparing the first story. Your cards will appear here."}
                    </p>
                  </div>
                )}
              </section>

              {state.round && <ResultsPanel round={state.round} myId={myId} />}
            </div>

            <div className="grid min-w-0 gap-5 md:col-span-2 md:grid-cols-2 lg:col-span-1 lg:col-start-1 lg:row-start-1 lg:grid-cols-1">
              <section
                aria-label="Participants"
                className="pg-print min-w-0 bg-card p-[clamp(1rem,3vw,1.25rem)]"
              >
                <h2 className="flex flex-wrap items-baseline justify-between gap-2 font-display text-heading font-bold">
                  At the table
                  <span className="pg-kicker text-inksoft">{state.participants.length} seated</span>
                </h2>
                <div className="mt-3 max-h-[min(32rem,70dvh)] overflow-y-auto pr-1">
                  <PresenceList
                    participants={state.participants}
                    votedIds={state.round?.voted ?? []}
                    myId={myId}
                    revealed={state.round?.revealed ?? false}
                  />
                </div>
              </section>

              <section
                aria-label="Stories"
                className="pg-print min-w-0 bg-card p-[clamp(1rem,3vw,1.25rem)]"
              >
                <h2 className="font-display text-heading font-bold">Story queue</h2>
                <div className="mt-2 max-h-[min(32rem,70dvh)] overflow-y-auto pr-1">
                  <StoryQueue
                    stories={state.stories}
                    isHost={isHost}
                    onActivate={handleActivate}
                    disabled={!live}
                    confirmStoryId={confirmStoryId}
                  />
                </div>
                {isHost && (
                  <form onSubmit={handleAddStory} className="mt-3 flex flex-wrap gap-2">
                    <label className="sr-only" htmlFor="story-title">
                      Story title
                    </label>
                    <input
                      id="story-title"
                      value={storyTitle}
                      disabled={!live}
                      onChange={(event) => setStoryTitle(event.target.value)}
                      placeholder="Add a story"
                      maxLength={200}
                      autoComplete="off"
                      className="pg-input min-h-11 min-w-0 flex-1 basis-40 border-[1.5px] border-ink bg-paper px-3 py-2 text-body placeholder:text-inksoft disabled:opacity-60"
                    />
                    <button
                      type="submit"
                      disabled={!live}
                      className="pg-btn pg-print-sm min-h-11 shrink-0 bg-evergreen px-3.5 py-2 font-semibold text-paper hover:bg-felt"
                    >
                      Add
                    </button>
                  </form>
                )}
              </section>
            </div>
          </div>
        </main>
      )}

      <footer className="flex flex-wrap items-center justify-between gap-2 border-t border-line py-5 text-small text-inksoft">
        <span>PointGoblin is a real-time planning poker app and a backend portfolio project.</span>
        <a
          className="inline-flex min-h-11 min-w-11 items-center justify-center text-ink hover:text-evergreen"
          href="https://github.com/Abhisheklang"
          target="_blank"
          rel="noreferrer"
          aria-label="GitHub profile of Abhisheklang"
        >
          <GithubIcon />
        </a>
      </footer>
    </div>
  );
}

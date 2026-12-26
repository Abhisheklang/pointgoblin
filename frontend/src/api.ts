import type { RoomState } from "./types";

// VITE_API_URL may be empty (same origin), a path prefix ("/pointgoblin"),
// or an absolute URL with a path prefix ("https://host/pointgoblin").
// It is normalised once here so REST and the socket always agree, and a
// malformed value becomes a readable configuration error instead of a
// throw inside an effect (B4, B9).
const RAW_API_URL = (import.meta.env.VITE_API_URL as string | undefined)?.trim() ?? "";

function normaliseBase(raw: string): { base: string; error: string | null } {
  if (!raw) {
    return { base: "", error: null };
  }
  const stripped = raw.replace(/\/+$/, "");
  if (stripped.startsWith("/")) {
    return { base: stripped, error: null };
  }
  try {
    const url = new URL(stripped);
    if (url.protocol !== "http:" && url.protocol !== "https:") {
      return { base: "", error: "VITE_API_URL must start with http:// or https://." };
    }
    return { base: `${url.origin}${url.pathname.replace(/\/+$/, "")}`, error: null };
  } catch {
    return {
      base: "",
      error: "VITE_API_URL is not a valid URL or path. Fix the frontend configuration.",
    };
  }
}

const normalised = normaliseBase(RAW_API_URL);

/** Origin plus optional path prefix, no trailing slash. Empty = same origin. */
export const apiOrigin = normalised.base;
/** REST base: every API route lives under `${apiBase}/...`. */
export const apiBase = `${apiOrigin}/api`;
export const API_CONFIG_ERROR: string | null = normalised.error;

const REQUEST_TIMEOUT_MS = 15_000;

export class ApiProblem extends Error {
  readonly code: string;
  readonly status: number;

  constructor(code: string, message: string, status = 0) {
    super(message);
    this.code = code;
    this.status = status;
  }
}

async function request<T>(path: string, init: RequestInit = {}, token?: string): Promise<T> {
  if (API_CONFIG_ERROR) {
    throw new ApiProblem("config_error", API_CONFIG_ERROR);
  }
  const headers = new Headers(init.headers);
  headers.set("Content-Type", "application/json");
  if (token) {
    headers.set("Authorization", `Bearer ${token}`);
  }
  // A hung request must not lock the form forever (B8).
  const controller = new AbortController();
  const timer = window.setTimeout(() => controller.abort(), REQUEST_TIMEOUT_MS);
  let response: Response;
  try {
    response = await fetch(`${apiOrigin}${path}`, {
      ...init,
      headers,
      signal: controller.signal,
    });
  } catch (problem) {
    if (problem instanceof DOMException && problem.name === "AbortError") {
      throw new ApiProblem(
        "timeout",
        "The server took too long to answer. Check your connection and try again.",
      );
    }
    throw new ApiProblem(
      "network_error",
      "The server could not be reached. Check your connection and try again.",
    );
  } finally {
    window.clearTimeout(timer);
  }
  const body: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    const problem = body as { error?: { code?: string; message?: string } } | null;
    throw new ApiProblem(
      problem?.error?.code ?? "request_failed",
      problem?.error?.message ?? "Something went wrong. Please try again.",
      response.status,
    );
  }
  return body as T;
}

function requireString(value: unknown, field: string): string {
  if (typeof value !== "string" || value.length === 0) {
    throw new ApiProblem("bad_response", `The server sent an incomplete reply (${field}).`);
  }
  return value;
}

interface TokenBody {
  access_token: string;
  name: string;
}

function checkedTokenBody(body: TokenBody): TokenBody {
  requireString(body?.access_token, "access_token");
  requireString(body?.name, "name");
  return body;
}

export async function register(name: string, email: string, password: string): Promise<TokenBody> {
  return checkedTokenBody(
    await request<TokenBody>("/api/auth/register", {
      method: "POST",
      body: JSON.stringify({ name, email, password }),
    }),
  );
}

export async function login(email: string, password: string): Promise<TokenBody> {
  return checkedTokenBody(
    await request<TokenBody>("/api/auth/login", {
      method: "POST",
      body: JSON.stringify({ email, password }),
    }),
  );
}

interface CreateRoomBody {
  room: { code: string; name: string };
  state: RoomState;
}

export async function createRoom(token: string, name: string): Promise<CreateRoomBody> {
  const body = await request<CreateRoomBody>(
    "/api/rooms",
    { method: "POST", body: JSON.stringify({ name }) },
    token,
  );
  requireString(body?.room?.code, "room.code");
  return body;
}

interface JoinBody {
  access_token: string;
  room: { code: string; name: string };
  state: RoomState;
}

export async function joinRoom(code: string, name: string): Promise<JoinBody> {
  const body = await request<JoinBody>("/api/rooms/join", {
    method: "POST",
    body: JSON.stringify({ code: code.toUpperCase(), name }),
  });
  requireString(body?.access_token, "access_token");
  requireString(body?.room?.code, "room.code");
  return body;
}

/**
 * Exchange the long-lived session token for a short-lived, single-purpose
 * WebSocket ticket over HTTPS, so the session token itself never appears
 * in a socket URL (and therefore never in proxy or server logs).
 *
 * ASSUMED BACKEND CONTRACT (lane A): POST `${apiBase}/auth/ws-ticket`
 * with `Authorization: Bearer <session token>` and JSON body
 * `{ room_code: string }`, returning `{ ticket: string }`. The ticket is
 * then passed as `?ticket=...` on the socket URL. There is deliberately
 * no fallback to putting the session token in the URL: if the ticket
 * request fails, the caller shows a visible connection error.
 */
export async function getWsTicket(token: string, roomCode: string): Promise<string> {
  const body = await request<{ ticket?: unknown }>(
    "/api/auth/ws-ticket",
    { method: "POST", body: JSON.stringify({ room_code: roomCode }) },
    token,
  );
  return requireString(body?.ticket, "ticket");
}

/** Socket URL carrying only the short-lived ticket, honouring any path prefix. */
export function socketUrl(code: string, ticket: string): string {
  const path = `/ws/rooms/${encodeURIComponent(code)}?ticket=${encodeURIComponent(ticket)}`;
  if (apiOrigin.startsWith("http://") || apiOrigin.startsWith("https://")) {
    const url = new URL(apiOrigin);
    const protocol = url.protocol === "https:" ? "wss:" : "ws:";
    const prefix = url.pathname.replace(/\/+$/, "");
    return `${protocol}//${url.host}${prefix}${path}`;
  }
  const protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
  return `${protocol}//${window.location.host}${apiOrigin}${path}`;
}

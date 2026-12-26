import type { RoomState, SocketMessage } from "./types";

// Every socket frame is validated before it reaches React state. One
// malformed or unexpected message must never blank the page (B4).

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function isStringArray(value: unknown): value is string[] {
  return Array.isArray(value) && value.every((item) => typeof item === "string");
}

function isRoomState(value: Record<string, unknown>): boolean {
  const room = value.room;
  if (!isRecord(room) || typeof room.code !== "string" || typeof room.name !== "string") {
    return false;
  }
  if (room.host_name !== null && typeof room.host_name !== "string") {
    return false;
  }
  if (!isStringArray(value.deck) || value.deck.length === 0) {
    return false;
  }
  if (
    !Array.isArray(value.participants) ||
    !value.participants.every(
      (person) =>
        isRecord(person) &&
        typeof person.id === "string" &&
        typeof person.name === "string" &&
        typeof person.is_host === "boolean",
    )
  ) {
    return false;
  }
  const statuses = ["pending", "active", "revealed", "done"];
  if (
    !Array.isArray(value.stories) ||
    !value.stories.every(
      (story) =>
        isRecord(story) &&
        typeof story.id === "string" &&
        typeof story.title === "string" &&
        typeof story.status === "string" &&
        statuses.includes(story.status),
    )
  ) {
    return false;
  }
  const round = value.round;
  if (round === null) {
    return true;
  }
  if (
    !isRecord(round) ||
    typeof round.story_id !== "string" ||
    typeof round.revealed !== "boolean" ||
    !isStringArray(round.voted) ||
    typeof round.vote_count !== "number" ||
    !Number.isFinite(round.vote_count)
  ) {
    return false;
  }
  const results = round.results;
  if (results === null) {
    return true;
  }
  return (
    isRecord(results) &&
    Array.isArray(results.votes) &&
    results.votes.every(
      (vote) =>
        isRecord(vote) &&
        typeof vote.id === "string" &&
        typeof vote.name === "string" &&
        typeof vote.value === "string",
    ) &&
    (results.average === null ||
      (typeof results.average === "number" && Number.isFinite(results.average))) &&
    (results.agreement === null ||
      (typeof results.agreement === "number" && Number.isFinite(results.agreement)))
  );
}

/** Parse and validate one raw socket frame. Returns null for anything unusable. */
export function parseSocketMessage(raw: unknown): SocketMessage | null {
  if (typeof raw !== "string") {
    return null;
  }
  let value: unknown;
  try {
    value = JSON.parse(raw);
  } catch {
    return null;
  }
  if (!isRecord(value) || typeof value.type !== "string") {
    return null;
  }
  switch (value.type) {
    case "state":
      return isRoomState(value) ? (value as unknown as RoomState) : null;
    case "you":
      return typeof value.id === "string" &&
        typeof value.name === "string" &&
        typeof value.is_host === "boolean"
        ? (value as unknown as SocketMessage)
        : null;
    case "error":
      return typeof value.message === "string"
        ? {
            type: "error",
            code: typeof value.code === "string" ? value.code : "error",
            message: value.message,
          }
        : null;
    case "pong":
      return { type: "pong" };
    case "ack":
      return { type: "ack", action: typeof value.action === "string" ? value.action : undefined };
    default:
      return null;
  }
}

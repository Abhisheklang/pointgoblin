// Display deck for the home and About pages. It mirrors the server deck
// in backend/app/services.py (DECK); the room itself renders the deck
// the server sends in room state, which is the source of truth there.
export const DECK = ["0", "1", "2", "3", "5", "8", "13", "21", "?", "pass"];

export function cardLabel(value: string): string {
  return value === "pass" ? "Pass" : value;
}

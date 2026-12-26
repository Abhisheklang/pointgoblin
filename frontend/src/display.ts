// Shared display helpers: duplicate names stay distinguishable (B14) and
// avatar initials survive emoji and leading spaces.

export function displayName(name: string): string {
  const trimmed = name.trim();
  return trimmed.length > 0 ? trimmed : "Unnamed";
}

export function initialOf(name: string): string {
  const trimmed = name.trim();
  if (!trimmed) {
    return "?";
  }
  // First code point, not first UTF-16 unit, so emoji stay whole.
  const first = [...trimmed][0] ?? "?";
  return first.toUpperCase();
}

/**
 * Returns a label per id. When two people share a display name, each gets
 * a short stable suffix from their id so rows can be told apart.
 */
export function disambiguatedNames(
  people: Array<{ id: string; name: string }>,
): Map<string, string> {
  const counts = new Map<string, number>();
  for (const person of people) {
    const key = displayName(person.name).toLowerCase();
    counts.set(key, (counts.get(key) ?? 0) + 1);
  }
  const labels = new Map<string, string>();
  for (const person of people) {
    const base = displayName(person.name);
    const duplicated = (counts.get(base.toLowerCase()) ?? 0) > 1;
    labels.set(person.id, duplicated ? `${base} (#${person.id.slice(-4)})` : base);
  }
  return labels;
}

/** At most one decimal place, never a repeating decimal (B15). */
export function formatAverage(average: number | null): string {
  if (average === null || !Number.isFinite(average)) {
    return "No numeric cards";
  }
  const rounded = Math.round(average * 10) / 10;
  return Number.isInteger(rounded) ? String(rounded) : rounded.toFixed(1);
}

/** Whole percent, clamped so it always fits the stamp (B15). */
export function formatAgreement(agreement: number | null): string | null {
  if (agreement === null || !Number.isFinite(agreement)) {
    return null;
  }
  return `${Math.min(100, Math.max(0, Math.round(agreement)))}%`;
}

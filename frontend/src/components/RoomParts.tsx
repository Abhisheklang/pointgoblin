import { cardLabel } from "../deck";
import { disambiguatedNames, formatAgreement, formatAverage, initialOf } from "../display";
import type { Participant, RoundState, StoryItem } from "../types";

/*
  Player cards, the middle of the room screen. Face-down hatched card
  means voted, dashed empty slot means thinking, revealed card shows
  the value with lowest and highest marked. This list is also the
  accessible presence list, read once.
*/
export function PlayerCards({
  participants,
  round,
  myId,
}: {
  participants: Participant[];
  round: RoundState | null;
  myId: string | null;
}) {
  const labels = disambiguatedNames(participants);
  const revealed = round?.revealed ?? false;
  const voteById = new Map((round?.results?.votes ?? []).map((vote) => [vote.id, vote.value]));
  const numeric = [...voteById.values()]
    .map((value) => Number(value))
    .filter((value) => Number.isFinite(value));
  const lowest = numeric.length > 1 ? Math.min(...numeric) : null;
  const highest = numeric.length > 1 ? Math.max(...numeric) : null;

  if (participants.length === 0) {
    return <p className="text-small text-inksoft">Waiting for people to arrive.</p>;
  }
  return (
    <ul
      aria-label="People in this room"
      className="grid grid-cols-[repeat(auto-fit,minmax(min(100%,4.1rem),1fr))] sm:grid-cols-[repeat(auto-fill,minmax(min(100%,5.25rem),7.5rem))] gap-[clamp(0.75rem,2.5vw,1.5rem)]"
    >
      {participants.map((person) => {
        const hasVoted = (round?.voted ?? []).includes(person.id);
        const isMe = myId !== null && person.id === myId;
        const label = labels.get(person.id) ?? person.name;
        const value = voteById.get(person.id);
        const numericValue = value !== undefined ? Number(value) : NaN;
        const tag =
          revealed &&
          Number.isFinite(numericValue) &&
          lowest !== null &&
          highest !== null &&
          lowest !== highest
            ? numericValue === lowest
              ? "Lowest"
              : numericValue === highest
                ? "Highest"
                : null
            : null;
        const status = revealed
          ? value !== undefined
            ? `revealed ${cardLabel(value)}`
            : "no card"
          : hasVoted
            ? "card in"
            : "thinking";
        return (
          <li
            key={person.id}
            className="pg-pop min-w-0"
            aria-label={`${label}${isMe ? ", you" : ""}${person.is_host ? ", host" : ""}, ${status}`}
          >
            <div
              aria-hidden="true"
              className={`relative flex aspect-[3/4.1] items-center justify-center rounded-2xl border ${
                revealed && value !== undefined
                  ? isMe
                    ? "border-ink bg-ink text-white"
                    : "border-line bg-card text-ink shadow-[0_10px_24px_-14px_rgba(20,24,26,0.35)]"
                  : hasVoted
                    ? "pg-cardback border-line"
                    : "border-dashed border-[#c9cec9] bg-card"
              }`}
            >
              {revealed && value !== undefined ? (
                <span className="pg-flip px-1 text-[clamp(1.6rem,5vw,2.4rem)] leading-none font-extrabold tracking-tight">
                  {cardLabel(value)}
                </span>
              ) : hasVoted ? (
                <span className="flex h-9 w-9 items-center justify-center rounded-full bg-parchment text-small font-bold text-evergreen">
                  {initialOf(person.name)}
                </span>
              ) : (
                <span className="px-1 text-center text-small font-medium text-inksoft">
                  Thinking
                </span>
              )}
              {tag && (
                <span
                  className={`absolute -top-2.5 left-1/2 -translate-x-1/2 rounded-full px-2 py-0.5 text-[0.68rem] font-bold tracking-wide whitespace-nowrap uppercase ${
                    tag === "Highest" ? "bg-evergreen text-white" : "bg-parchment text-brassdeep"
                  }`}
                >
                  {tag}
                </span>
              )}
            </div>
            <p className="mt-2.5 truncate text-center text-small font-semibold" title={label}>
              {label}
              {isMe && <span className="text-inksoft"> (You)</span>}
            </p>
            {person.is_host && (
              <p className="text-center text-[0.68rem] font-bold tracking-[0.14em] text-inksoft uppercase">
                Host
              </p>
            )}
          </li>
        );
      })}
    </ul>
  );
}

export function StoryQueue({
  stories,
  isHost,
  onActivate,
  disabled,
  confirmStoryId,
}: {
  stories: StoryItem[];
  isHost: boolean;
  onActivate: (storyId: string) => void;
  disabled: boolean;
  confirmStoryId: string | null;
}) {
  if (stories.length === 0) {
    return (
      <p className="text-small text-inksoft">
        No stories yet. The host adds the first story and voting opens right away.
      </p>
    );
  }
  return (
    <ol className="flex flex-col gap-1" aria-label="Story queue">
      {stories.map((story) => {
        const current = story.status === "active" || story.status === "revealed";
        return (
          <li
            key={story.id}
            className={`pg-pop flex min-w-0 flex-wrap items-center justify-between gap-x-2 gap-y-1 rounded-xl px-3 py-2.5 ${
              current ? "bg-parchment" : ""
            }`}
          >
            <span className="min-w-0 flex-1 basis-36">
              <span className="block text-body leading-snug font-semibold break-words">
                {story.title}
              </span>
              <span className="text-small text-inksoft">
                {story.status === "active" && "Voting now"}
                {story.status === "revealed" && "Revealed"}
                {story.status === "pending" && "Queued"}
                {story.status === "done" && "Finished"}
              </span>
            </span>
            {isHost && (story.status === "pending" || story.status === "done") && (
              <button
                type="button"
                disabled={disabled}
                onClick={() => onActivate(story.id)}
                aria-label={
                  confirmStoryId === story.id
                    ? `Confirm switching to ${story.title}. The current round will be replaced.`
                    : `${story.status === "done" ? "Run again" : "Start"} ${story.title}`
                }
                className={`pg-btn min-h-11 shrink-0 rounded-full px-3.5 py-1.5 text-small font-semibold ${
                  confirmStoryId === story.id
                    ? "bg-clay text-white"
                    : "border border-line bg-card text-ink hover:border-ink"
                }`}
              >
                {confirmStoryId === story.id
                  ? "Confirm switch"
                  : story.status === "done"
                    ? "Run again"
                    : "Start"}
              </button>
            )}
          </li>
        );
      })}
    </ol>
  );
}

export function ResultsPanel({ round, myId }: { round: RoundState; myId: string | null }) {
  if (!round.revealed) {
    return null;
  }
  const results = round.results;
  if (results === null) {
    return (
      <section
        aria-label="Results"
        className="rounded-2xl border border-line bg-card p-[clamp(1rem,4vw,1.5rem)]"
      >
        <p className="pg-kicker text-inksoft">The reveal</p>
        <p role="status" className="mt-2 text-body text-inksoft">
          Cards are face up. Waiting for the results to arrive. If this stays here, check the
          connection status above.
        </p>
      </section>
    );
  }
  const agreement = formatAgreement(results.agreement);
  return (
    <section
      aria-label="Results"
      className="pg-enter flex min-w-0 flex-wrap items-center gap-x-[clamp(1.25rem,5vw,3rem)] gap-y-4 rounded-2xl border border-line bg-card p-[clamp(1rem,4vw,1.5rem)]"
    >
      <div className="min-w-0">
        <p className="pg-kicker text-inksoft">Average</p>
        <p className="mt-1 text-[clamp(2.2rem,8vw,3.4rem)] leading-none font-extrabold tracking-tight break-words">
          {formatAverage(results.average)}
        </p>
        <p className="mt-1.5 max-w-[16rem] text-small text-inksoft">
          Numeric cards only. Question mark and Pass are shown on the cards but left out.
          {results.average === null && " Nobody played a numeric card this round."}
        </p>
      </div>
      {agreement !== null && (
        <div className="min-w-0">
          <p className="pg-kicker text-inksoft">Agreement</p>
          <p className="mt-1 text-[clamp(2.2rem,8vw,3.4rem)] leading-none font-extrabold tracking-tight text-evergreen">
            {agreement}
          </p>
          <p className="mt-1.5 max-w-[16rem] text-small text-inksoft">
            Share of cards on the most common numeric value.
          </p>
        </div>
      )}
      <p className="sr-only">
        {results.votes.length === 0
          ? "Nobody voted on this story."
          : `${results.votes.length} cards revealed${myId ? "" : ""}.`}
      </p>
    </section>
  );
}

export function RoomSkeleton() {
  return (
    <div role="status" aria-label="Connecting to the room" aria-busy="true">
      <span className="sr-only">Connecting to the room. Loading the room.</span>
      <div className="grid grid-cols-1 gap-6 lg:grid-cols-[19rem_minmax(0,1fr)]" aria-hidden="true">
        <div className="pg-skeleton order-2 h-72 rounded-3xl border border-line bg-card lg:order-1" />
        <div className="pg-skeleton order-1 h-96 rounded-3xl border border-line bg-card lg:order-2" />
      </div>
    </div>
  );
}

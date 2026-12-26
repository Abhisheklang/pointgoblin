import { disambiguatedNames, formatAgreement, formatAverage, initialOf } from "../display";
import type { Participant, RoundState, StoryItem } from "../types";

export function PresenceList({
  participants,
  votedIds,
  myId,
  revealed,
}: {
  participants: Participant[];
  votedIds: string[];
  myId: string | null;
  revealed: boolean;
}) {
  if (participants.length === 0) {
    return <p className="text-small text-inksoft">Waiting for people to arrive.</p>;
  }
  const labels = disambiguatedNames(participants);
  return (
    <ul className="flex flex-col gap-2.5" aria-label="People in this room">
      {participants.map((person) => {
        const hasVoted = votedIds.includes(person.id);
        const isMe = myId !== null && person.id === myId;
        const label = labels.get(person.id) ?? person.name;
        return (
          <li
            key={person.id}
            className="pg-pop flex min-w-0 items-center justify-between gap-2 border-[1.5px] border-ink bg-card px-3 py-2"
          >
            <span className="flex min-w-0 items-center gap-2.5">
              <span
                className={`flex h-8 w-8 shrink-0 items-center justify-center rounded-full font-display text-body font-bold ${
                  person.is_host ? "bg-brass text-ink" : "bg-evergreen text-paper"
                }`}
                aria-hidden="true"
              >
                {initialOf(person.name)}
              </span>
              <span className="min-w-0">
                <span
                  className="block text-body leading-tight font-medium break-words"
                  title={label}
                >
                  {label}
                  {isMe && (
                    <span className="ml-2 border border-evergreen px-1.5 py-0.5 align-middle text-[0.7rem] font-bold tracking-wide text-evergreen uppercase">
                      You
                    </span>
                  )}
                </span>
                {person.is_host && <span className="pg-kicker block text-brassdeep">Host</span>}
              </span>
            </span>
            {hasVoted ? (
              <span className="flex shrink-0 items-center gap-1.5">
                <span
                  className="pg-cardback inline-block h-5 w-3.5 rounded-[3px] border border-ink"
                  aria-hidden="true"
                />
                <span className="pg-kicker text-evergreen">
                  {revealed ? "Revealed" : "Card in"}
                </span>
              </span>
            ) : (
              <span className="pg-kicker shrink-0 text-inksoft">
                {revealed ? "No card" : "Thinking"}
              </span>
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
        No stories yet. The host adds the first story and voting opens right away. Later stories
        wait in this queue until the host starts them.
      </p>
    );
  }
  return (
    <ol className="flex flex-col" aria-label="Story queue">
      {stories.map((story, index) => (
        <li
          key={story.id}
          className={`pg-pop flex min-w-0 flex-wrap items-center justify-between gap-x-3 gap-y-2 border-b border-line py-2.5 last:border-b-0 ${
            story.status === "active" || story.status === "revealed" ? "bg-parchment/70" : ""
          }`}
        >
          <span className="flex min-w-0 flex-1 basis-40 items-baseline gap-3">
            <span className="font-display text-heading font-bold text-brassdeep" aria-hidden="true">
              {String(index + 1).padStart(2, "0")}
            </span>
            <span className="min-w-0">
              {/* Full title always readable, never silently cut (B14). */}
              <span className="block text-body font-medium break-words">{story.title}</span>
              <span className="pg-kicker text-inksoft">
                {story.status === "active" && "Voting now"}
                {story.status === "revealed" && "Revealed"}
                {story.status === "pending" && "Waiting"}
                {story.status === "done" && "Finished"}
              </span>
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
              className={`pg-btn pg-print-sm min-h-11 shrink-0 px-3 py-1.5 text-small font-semibold ${
                confirmStoryId === story.id
                  ? "bg-clay text-paper"
                  : "bg-paper text-ink hover:bg-parchment"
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
      ))}
    </ol>
  );
}

export function ResultsPanel({ round, myId }: { round: RoundState; myId: string | null }) {
  if (!round.revealed) {
    return null;
  }
  const results = round.results;
  if (results === null) {
    // Revealed but no numbers yet: say so instead of showing nothing (B15).
    return (
      <section aria-label="Results" className="pg-print bg-card p-[clamp(1rem,4vw,1.5rem)]">
        <p className="pg-kicker text-brassdeep">The reveal</p>
        <p role="status" className="mt-2 text-body text-inksoft">
          Cards are face up. Waiting for the results to arrive. If this stays here, check the
          connection status above.
        </p>
      </section>
    );
  }
  const labels = disambiguatedNames(results.votes);
  const agreement = formatAgreement(results.agreement);
  return (
    <section
      aria-label="Results"
      className="pg-enter pg-print relative min-w-0 bg-card p-[clamp(1rem,4vw,1.5rem)]"
    >
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div className="min-w-0">
          <p className="pg-kicker text-brassdeep">The reveal</p>
          <div className="mt-2 flex flex-wrap items-end gap-3">
            <p className="font-display text-[clamp(2.4rem,9vw,4.2rem)] leading-[0.9] font-black break-words text-ink">
              {formatAverage(results.average)}
            </p>
            <p className="pb-1 text-small font-medium text-inksoft">
              average of the
              <br />
              numeric cards
            </p>
          </div>
        </div>
        {agreement !== null && (
          <div
            className="pg-stamp flex h-[clamp(5.5rem,22vw,6.5rem)] w-[clamp(5.5rem,22vw,6.5rem)] shrink-0 flex-col items-center justify-center rounded-full border-[3px] border-double border-evergreen px-1 text-center text-evergreen"
            role="img"
            aria-label={`Agreement ${agreement}`}
          >
            <span className="font-display text-[clamp(1.4rem,6vw,1.875rem)] leading-none font-black">
              {agreement}
            </span>
            <span className="pg-kicker mt-1">Agreement</span>
          </div>
        )}
      </div>
      <p className="mt-3 max-w-prose text-small leading-relaxed text-inksoft">
        The average counts numeric cards only. Question mark and Pass cards are shown below but left
        out of the average. Agreement is the share of all cards in that picked the most common
        numeric value, so Pass and question mark cards lower it.
        {results.average === null &&
          " Nobody played a numeric card this round, so there is no average to show."}
      </p>
      <div className="pg-flip-scene mt-5">
        <ul className="grid grid-cols-[repeat(auto-fit,minmax(min(100%,7rem),1fr))] gap-2.5">
          {results.votes.map((vote, index) => {
            const isMe = myId !== null && vote.id === myId;
            const label = labels.get(vote.id) ?? vote.name;
            return (
              <li
                key={vote.id}
                className={`pg-flip min-w-0 border-[1.5px] px-3 py-3 text-center ${
                  isMe ? "border-evergreen bg-parchment" : "border-ink bg-paper"
                }`}
                style={{ animationDelay: `${Math.min(index * 70, 700)}ms` }}
              >
                <span className="block font-display text-title leading-none font-black break-words">
                  {vote.value === "pass" ? "Pass" : vote.value}
                </span>
                <span className="pg-kicker mt-1.5 block text-inksoft break-words" title={label}>
                  {label}
                  {isMe ? " (You)" : ""}
                </span>
              </li>
            );
          })}
        </ul>
      </div>
      {results.votes.length === 0 && (
        <p className="mt-3 text-small text-inksoft">Nobody voted on this story.</p>
      )}
    </section>
  );
}

export function RoomSkeleton() {
  return (
    <div role="status" aria-label="Connecting to the room" aria-busy="true">
      <span className="sr-only">Connecting to the room. Loading the table.</span>
      <div
        className="grid grid-cols-1 gap-5 md:grid-cols-2 lg:grid-cols-[minmax(17rem,22rem)_minmax(0,1fr)]"
        aria-hidden="true"
      >
        <div className="pg-skeleton h-56 border-[1.5px] border-line bg-parchment md:col-span-2 lg:col-span-1 lg:col-start-2" />
        <div className="pg-skeleton h-64 border-[1.5px] border-line bg-parchment lg:col-start-1 lg:row-start-1" />
        <div className="pg-skeleton h-40 border-[1.5px] border-line bg-parchment lg:col-start-1" />
      </div>
    </div>
  );
}

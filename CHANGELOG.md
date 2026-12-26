# Changelog

All notable changes to PointGoblin are recorded here, newest first.
Versions follow semantic versioning: a patch release (1.0.1) carries
fixes, a minor release (1.1.0) adds features, and a major release
changes behaviour people rely on.

## How a release is cut

The version lives in four hand-synced places, and they must always agree:

1. `frontend/package.json` (`version`)
2. `frontend/package-lock.json` (both `version` fields; run
   `npm install --package-lock-only` in `frontend/` after editing
   `package.json` so the lock file follows)
3. `backend/pyproject.toml` (`project.version`)
4. `backend/app/main.py` (the `version` given to FastAPI)

To release: bump all four to the same new version, move the Unreleased
entries below under that version with the date, commit, then tag and
push the tag (`git tag v1.1.0`, `git push origin v1.1.0`). CI fails
when the four sites disagree, and the release workflow fails when the
tag does not match them, builds both Docker images, and publishes the
GitHub release.

## Unreleased

## 1.1.1 - 26 December 2026

* Refreshing the room after arriving from the register link returns
  straight to the room. Before, the saved room choice screen
  appeared and asked which room the host meant.

## 1.1.0 - 26 December 2026

* Room screen redesigned around the layout real planning poker tools
  use: invite rail with the room code and story queue, story bar,
  player cards that sit face down while voting and flip up with the
  lowest and highest marked, one deck row, and a status bar naming
  who is still thinking with the reveal action.
* On a phone the deck comes first and the invite rail moves below
  it. The layout is fluid at any width, with no sideways scrolling.
* Average and agreement now sit in one results panel under the
  status bar.

## 1.0.1 - 26 December 2026

* Docker Compose quickstart fixed: ENVIRONMENT and RATE_LIMIT_ENABLED
  now reach the API containers, so the documented trial start works and
  a load test run can turn rate limiting off for that run.
* Compose services restart on failure and report health, and nginx
  waits for healthy services before it starts serving.
* nginx sends security headers, hides its version, compresses text
  responses, and forwards the original scheme to the API.
* Redis keeps its data across restarts and caps its memory use.
* Load test and cross instance scripts check every response and report
  the failing status, use a fresh random account password per run, cap
  the client count at the room limit, and refuse non-local targets
  unless told otherwise.
* CI checks that the version sites agree, tests Python 3.11 and 3.12,
  lints the load test scripts, and builds and smoke tests the full
  Compose stack. Dependabot watches Python, npm, Docker and Actions
  dependencies, and a tag workflow publishes releases.
* README corrected on vote storage, hidden vote state, story
  activation, rate limiting coverage, and how each load script is run.
  The 720p recording and the two mobile screenshots are linked from the
  README, and the three November reports are marked as historical.

## 1.0.0 - 24 November 2026

First packaged version: host accounts, guest join by room code, hidden
voting with reveal, average and agreement scoring, presence, a story
queue, Redis publish and subscribe across two API instances, the React
frontend and landing page, Docker Compose delivery, and the load test
and cross instance scripts.

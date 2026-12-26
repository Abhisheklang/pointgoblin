# PointGoblin: Real-time Planning Poker, a Backend Portfolio Project

PointGoblin is a real-time planning poker application built as a backend portfolio project. It uses FastAPI, WebSockets, Redis pub/sub across two API instances, PostgreSQL, JWT auth, Docker and a React front end. A host opens a room, teammates join as guests with a short code, everyone votes in secret, and the host reveals all cards at the same moment. The result shows every vote, the average, and how much the team agrees.

[![Screen recording of a live PointGoblin session, from opening the room to the reveal](recordings/pointgoblin-planning-poker-live-demo.gif)](recordings/pointgoblin-planning-poker-live-demo-720p.mp4)

## Screenshots

![Landing page on a desktop](screenshots/planning-poker-online-landing-page-desktop.png)

![Room voting in progress, host view](screenshots/planning-poker-room-voting-in-progress-desktop.png)

![Votes hidden before the reveal, guest view](screenshots/planning-poker-room-votes-hidden-before-reveal.png)

![Results with average and agreement](screenshots/planning-poker-results-average-and-agreement-desktop.png)

### On a phone

<p>
  <img src="screenshots/planning-poker-online-landing-page-mobile.png" alt="Landing page on a phone" width="320">
  <img src="screenshots/planning-poker-room-voting-deck-mobile.png" alt="Voting deck in a room on a phone" width="320">
</p>

## Background, and what this project demonstrates

Planning poker is an estimation technique built on one rule: nobody sees a vote until everybody has voted. The rule exists because of anchoring. The first number spoken in a call pulls every later number toward it, so the group ends up measuring confidence instead of the work. PointGoblin implements that rule in the protocol itself: before the reveal, room state carries hashed voter ids and a vote count, with participant names listed separately, never values.

It exists to demonstrate, with running code:

* A real-time WebSocket API in FastAPI, with REST for accounts, rooms, and stories.
* State shared across two API instances through Redis publish and subscribe, proven by a cross instance check.
* Server side enforcement of hidden votes, reveal maths, and agreement scoring.
* Authentication split by role: JWT accounts for hosts, scoped guest tokens for one room.
* A load test script for checking how a room behaves with many clients connected at once.

## What was built

* Host accounts with registration and sign in, protected by hashed passwords and JSON Web Tokens.
* Guest access with a scoped token that works for one room only.
* A story queue where the host adds stories and chooses which one is live.
* The classic planning poker deck: 0, 1, 2, 3, 5, 8, 13, 21, a question mark, and a pass card.
* Hidden voting with a live count of who has voted, without showing any values.
* Host reveal and reset. Votes are stored in PostgreSQL as they are cast, the reveal publishes them, and a reset clears them for a fresh round.
* Live presence that shows who is in the room and who is still thinking.
* Rate limiting on registration, sign in, room creation and joining, room changes, and WebSocket messages.
* A responsive interface that works on a phone, a tablet, and a large monitor, with motion that respects reduced motion settings.

## How a demo session runs

1. The host creates an account and opens a room.
2. The host shares the six character room code with the team.
3. Guests enter their name and the code, then land inside the room.
4. The host adds a story. The first story opens for voting at once; later stories queue until the host makes one live.
5. Everyone picks a card. The room shows who has voted and hides what they picked.
6. The host reveals. Every card flips, and the average and agreement appear.
7. The team talks, resets if needed, and the host makes the next queued story live.

## Architecture

PointGoblin is split into a Python backend and a TypeScript frontend, and the backend can run as more than one API process.

* **API**: Python with FastAPI. REST routes handle accounts, rooms, stories, and votes. A WebSocket endpoint streams room state.
* **Layers**: Routes call services, services call repositories, and repositories own the database queries. Schemas validate every request and response.
* **Event bus**: Redis carries room events between API processes with publish and subscribe. One shared subscription connection per process fans messages out to local clients, and broadcasts are coalesced over a short window so join bursts do not flood the room.
* **Database**: PostgreSQL through SQLAlchemy stores users, rooms, stories, and votes. WebSocket handlers use short lived sessions, so a connected client never holds a database connection hostage.
* **Presence**: The list of people in a room lives in Redis with an expiry, separate from the permanent record.
* **Frontend**: React with TypeScript and Vite, styled with a small design system of colour, type, spacing, and motion tokens.
* **Delivery**: Docker Compose runs PostgreSQL, Redis, two API replicas, the frontend, and an nginx load balancer in front of all of it.

## Run it locally

### With Docker Compose

You need Docker with the Compose plugin.

```bash
cp .env.example .env
docker compose up --build
```

The example file is a local trial setup: it sets ENVIRONMENT=dev and carries placeholder values that the app refuses to run with in production mode. Compose passes ENVIRONMENT, JWT_SECRET, POSTGRES_PASSWORD and RATE_LIMIT_ENABLED from .env to the API containers and builds the database and Redis addresses itself. Before deploying anywhere real, set JWT_SECRET and POSTGRES_PASSWORD in .env to strong random values of your own (32 or more characters for JWT_SECRET, for example from `openssl rand -hex 32`) and set ENVIRONMENT=production.

Open http://localhost:8080 in a browser. The landing page loads first, and the app opens from there. Only nginx publishes a port; PostgreSQL, Redis, both APIs and the frontend stay on the private Compose network. Do not publish an API port directly: the API image trusts forwarded client addresses because nginx is its only ingress in this layout.

Deploying this stack as it stands: put a TLS terminator with certificates in front of nginx, because nginx itself serves plain HTTP. The schema is created on startup and there are no migrations yet, so an existing database volume does not pick up schema changes from a newer version. Back up the postgres_data volume before upgrading, and keep a copy you can roll back to. The /health endpoint answers through nginx with a plain status object and no data.

### Without Docker

You need Python 3.11 or newer, Node 22, PostgreSQL, and Redis.

```bash
cd backend
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
ENVIRONMENT=dev \
DATABASE_URL=postgresql+psycopg://postgres:postgres@localhost:5432/pointgoblin \
REDIS_URL=redis://localhost:6379/0 EVENT_BUS=redis \
JWT_SECRET="$(openssl rand -hex 32)" \
.venv/bin/uvicorn app.main:app --port 8000
```

Generate your own JWT_SECRET as shown; do not copy a secret value from any example. ENVIRONMENT=dev is for local work only.

In a second terminal:

```bash
cd frontend
npm install
npm run dev
```

Open http://localhost:5173 in a browser.

If Redis is not running, set EVENT_BUS to memory. The app then works inside one process, which is handy for a quick trial and for the test suite.

## Tests

The backend test suite covers accounts, room flow, voting rules, reveal maths, permissions, and a live WebSocket session where two clients share one room.

```bash
cd backend
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest tests -q
.venv/bin/ruff check app tests ../loadtest
.venv/bin/black --check --line-length 100 app tests ../loadtest
```

The frontend checks run with:

```bash
cd frontend
npm run lint
npm run format:check
npm run build
```

## Load test

The load test script connects many WebSocket clients to one room, measures connection time, then times a single vote travelling to every client, then has every client vote in one burst and times full convergence.

Two prerequisites, both easy to miss:

* Install the script dependencies: `pip install -r loadtest/requirements.txt`, or the backend dev requirements, which include the same packages.
* Run the stack under test with RATE_LIMIT_ENABLED=false. Every client joins from one IP address, and the normal join rate limit stops the run at client 21. That setting is for a local test stack only; turn rate limiting back on afterwards and never deploy with it off.

Against the no-Docker API on port 8000, started with RATE_LIMIT_ENABLED=false in its environment:

```bash
cd backend
.venv/bin/python ../loadtest/load_test.py --clients 300 --base http://localhost:8000
```

Against the Compose stack, set RATE_LIMIT_ENABLED=false in .env, restart the stack, and point the script at nginx on port 8080, since the API ports are not published:

```bash
python3 loadtest/load_test.py --clients 300 --base http://localhost:8080
```

The client count is capped at 300, the room participant limit. The script creates a host account with a fresh random password and leaves that account and room in the database. It refuses a non-localhost target unless you pass --allow-remote.

A second script, `loadtest/cross_instance_check.py`, checks the two instance setup: a guest connected to one API instance votes, and a host connected to a second instance receives the update through Redis. The Compose stack cannot provide it as shipped because its API ports are not published, so start two API processes by hand against the same PostgreSQL and Redis, both with EVENT_BUS=redis:

```bash
cd backend
# terminal one
ENVIRONMENT=dev JWT_SECRET="$(openssl rand -hex 32)" EVENT_BUS=redis \
  .venv/bin/uvicorn app.main:app --port 8000
# terminal two, same JWT_SECRET value as terminal one
ENVIRONMENT=dev JWT_SECRET="<the same value>" EVENT_BUS=redis \
  .venv/bin/uvicorn app.main:app --port 8001
# terminal three
.venv/bin/python ../loadtest/cross_instance_check.py
```

Both processes also need DATABASE_URL and REDIS_URL pointing at the shared services when those are not on the default local addresses.

## Animation

Motion in PointGoblin explains a change of state, nothing more. Durations and easing live in one place in the theme: 120 ms for small feedback, 200 ms for entrances, and 450 ms for the card reveal. Animations use transforms and opacity only. When a person asks their system for reduced motion, the app honours it and the animations switch off.

## Technical notes

### What is planning poker?

Planning poker is an estimation technique from agile software development. The team discusses a story, each person secretly picks a card with a story point value, and all cards are revealed together. The team then agrees on one estimate.

### Why do votes stay hidden?

Hidden votes stop anchoring. When the first estimate is spoken out loud, later estimates drift toward it, and the team ends up measuring confidence instead of the work. Revealing every card at once keeps each judgement independent.

### What does the agreement number mean?

Agreement is the share of numeric votes that match the most common value. High agreement means the team already sees the story the same way. Low agreement is useful too, because it points at the misunderstanding the team should talk about.

### Can guests vote without an account?

Yes. Only the host needs an account. Guests join with the room code and a display name, and their token works for that room only.

## Project layout

```text
backend/      FastAPI app with routes, services, repositories, and tests
frontend/     React app plus the static landing page
loadtest/     WebSocket load test and the cross instance check
nginx/        Load balancer configuration for Compose
screenshots/  The desktop and phone screenshots shown above
recordings/   The animated preview shown above and the 720p recording it links to
CHANGELOG.md  Release history and how a version is cut
```

The current version is 1.0.1. See CHANGELOG.md for what changed and how the version is kept in sync across the frontend, the backend package, and the API.

## Credits and licence

Developed by [Abhisheklang](https://github.com/Abhisheklang).

Copyright PointGoblin Contributors. Released under the MIT licence. See the LICENSE file.

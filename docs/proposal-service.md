# Proposal: skillharness as a service

Status: draft, 2026-12-01, for discussion. Nothing built. The question it answers: what would a
developer need so that they connect their own front end to skillharness and never write a backend?

## The observation

product-unfold's backend is about 800 lines. Almost none of it is about figures:

| File | Lines | About figures? |
|---|---|---|
| `app/api.py` | 167 | no: create a run, stream its events, serve its files, health, config, CORS |
| `app/service.py` | 167 | no: start a run in the background, let a browser follow it, pick local or Modal, local or R2 |
| `app/modal_app.py` | 221 | no: the Modal function that runs the library, the image built from the lock, infra numbers |
| `app/deploy.py`, `app/modal_runner.py`, `app/config.py` | 138 | no: deploy the Modal app, call it from Render, read the environment |
| `app/cli.py`, `app/skills.py` | 112 | partly: level and depth become manifest variables |
| `app/unfold.harness.yaml` | | yes, and it is data, not code |

Every consumer of the library would write the same 700 lines again: an HTTP (Hypertext Transfer
Protocol) endpoint to start a run, an SSE (Server-Sent Events) stream of the run's events, a route
that serves the run folder, a way to run commands remotely, a deploy recipe. The library should
ship them, so that a consumer is a skill folder, a manifest and a front end.

Two forms, in this order:

1. **Self-hosted.** `skillharness serve` is a process the developer runs: locally, in Docker, on
   Render, on Modal. Their keys, their accounts, their bill.
2. **Hosted.** The same service run by us, with tenants. The developer gets an API key and a URL.

## 1. Self-hosted: `skillharness serve`

A FastAPI application inside the library, behind an optional extra (`skillharness[service]`, which
adds FastAPI and uvicorn; both are small). Everything it does is what product-unfold does today,
with the figure vocabulary removed.

### The API

| Route | What it does |
|---|---|
| `GET /health` | ok, runner kind, store kind, library version, skill names and hashes |
| `GET /skills` | the loaded skills: name, hash, profiles with their minutes, variables the prompt expects, models |
| `POST /runs` | body: skill, prompt, profile, model, vars; returns the run id |
| `GET /runs/{id}/events` | SSE: the library's events as they happen, by `event.type`, then closes; reconnecting replays from the store |
| `GET /runs/{id}` | `result.json` when the run is over, else the status |
| `GET /runs/{id}/files/{key}` | a file from the run folder: the artifact, an image, the transcript |
| `GET /` | redirects to a configured front end URL, or serves a plain page when none is set |

The event stream is the library's contract unchanged. The run folder is served as it is, which is
why no new storage layout is needed. Only keys inside the run's own folder are served (the store's
`check_key` rule), and the transcript route can be switched off for a public deployment.

### Configuration, by environment

The same choice product-unfold makes with `UNFOLD_RUNNER` and `UNFOLD_STORE`, named for the library:

```
SKILLHARNESS_SKILLS=./skills/unfold:./skills/chart      folders (each with or beside its manifest)
SKILLHARNESS_RUNNER=local | modal
SKILLHARNESS_STORE=local | s3
SKILLHARNESS_STORE_PATH=./runs                          local
S3_BUCKET, S3_ENDPOINT, S3_ACCESS_KEY_ID, S3_SECRET_ACCESS_KEY   s3 (R2 is one endpoint shape)
SKILLHARNESS_MODELS=claude-opus-5-5,gpt-6.1-sol         the models a client may pick
SKILLHARNESS_FRONTEND_URL, SKILLHARNESS_CORS_ORIGINS    the browser side
ANTHROPIC_API_KEY, OPENAI_API_KEY, MODAL_TOKEN_ID, ...  as now
```

A `harness.yaml` may additionally declare the variables its prompt expects (`vars: {level:
{choices: [...]}}`), so `/skills` can tell a front end which dropdowns to draw. That is the one
manifest addition this proposal needs; everything else is already there.

### Running commands remotely: `skillharness deploy modal`

product-unfold's `modal_app.py` and `deploy.py` become library code: build the sandbox image from the
manifest's `sandbox` section and the skill at its hash, build the run image from the lock, publish
the `run` function, and give `serve` a runner that calls it. The service process then needs no Node,
no Chromium and no skill dependencies: Render's smallest plan is enough, as it is today.

The Modal call id goes into the run folder when a run starts, so a service that restarts can
reattach to a run that is still going. This is the one piece of state the library deliberately kept
out of the design, and it belongs in the store, not in a database.

### Deploy recipes, in the repository

A `Dockerfile`, a Render blueprint, a Fly configuration and a Modal web-endpoint variant (the whole
service on Modal, no second host), each a file in `deploy/` with a paragraph in the README. The user
picks one, sets the environment, and points a front end at the URL.

### The front end side

A small TypeScript package, `@skillharness/client`: `startRun`, `followRun` (an EventSource with
typed events), `fileUrl`. Framework neutral. product-unfold's Nuxt pages are the first user and the
test. Without it, the README documents the four fetch calls; with it, a developer's page is a form
and a listener.

### What product-unfold becomes

Its `backend/` shrinks to the manifest, a `vars` section that maps level and depth, the theme switch
on the page route (its one figure-specific piece of code) and the Render blueprint. Its front end
keeps the same four calls. That shrink is the proof that the service is general, and it is the first
milestone.

## 2. Hosted: the same service, with tenants

Once the self-hosted form exists, hosting it is a product decision more than a technical one. The
parts that do not exist yet and cannot be avoided:

- **Tenants and API keys.** A developer signs up, gets a key, and the key scopes every route: their
  skills, their runs, their files. This is the first database the project has: tenants, keys, skill
  uploads, run ownership, usage.
- **Skill upload.** A tenant pushes a skill folder and its manifest (a zip, or a git URL at a commit).
  The service builds the sandbox image for it on Modal, as `deploy` does, and keeps the hash.
- **Who pays for the model.** Two options, and the order matters:
  - **BYOK (bring your own key) first.** The tenant stores their Anthropic or OpenAI key with us,
    encrypted, and their runs bill their account. We pay Modal and storage, which are cents per run,
    and can cap them per tenant. This is the version that can open without a billing system.
  - **Metered later.** We hold the provider keys, charge the tenant per run or per token with a
    margin, and need Stripe, invoices, quotas, abuse controls and a support inbox. This is a
    business, and it should wait until BYOK shows that people come.
- **Limits.** Per-tenant caps on concurrent runs, sandbox seconds per day and stored bytes, enforced
  before a run starts; the manifest's profiles already cap each run.
- **A page.** A developer can start from the API, but a hosted product also wants one generic page
  (a form from `/skills`, the event stream, the result) so that a skill can be tried before any front
  end exists. product-unfold's page, with the figure words taken out, is close to it.

Nothing in the library changes for hosting; it is a layer above `serve`.

## Order

1. `skillharness serve` with the local runner and the local store, the API above, a test that drives
   the chart example through it. Release.
2. `skillharness deploy modal` and the S3 store wired into `serve`; product-unfold's backend moves
   onto it and its own `api.py`, `service.py` and `modal_app.py` are deleted. Render redeploy.
3. The deploy recipes and the TypeScript client, with product-unfold's front end on the client.
4. Hosted, BYOK, by invitation: tenants, keys, upload, limits, the generic page.
5. Metered hosting, if 4 shows demand.

Steps 1 to 3 are library work and cost nothing to run beyond the evals already recorded. Step 4 is
where recurring costs and obligations start (holding other people's keys, paying their sandboxes),
and it should be a deliberate decision at that point, not a default.

## Where I disagree with the framing, and what I propose instead

- **"The average human" is not the audience of a service.** A person with a front end to connect
  is a developer. For a non-developer the unlock is a page, not an API: the hosted form must ship
  the generic page, or it unlocks nothing for them. Both are in the plan above, but the page is what
  makes the second audience real.
- **Hosting is not the next step; the self-hosted service is.** Hosting for others means paying for
  their sandboxes or holding their keys, plus a database, accounts and quotas, which `docs/plan-v1.md`
  put at v1.1 and v2 for good reasons, and the standing rule in this project is to save money. The
  self-hosted service is 80 percent of the value (no backend to write), costs nothing to run, and is
  the prerequisite for hosting anyway. Do it first, prove it on product-unfold, then decide on
  hosting with the numbers in hand.
- **Keep the library and the service in one repository but separable.** `skillharness[service]` as
  an extra, so a consumer who already has a backend (or wants the Claude Agent SDK runner later)
  takes the library alone and pays nothing for FastAPI.

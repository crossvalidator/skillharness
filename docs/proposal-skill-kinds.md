# Proposal: other kinds of skills

Status: draft, 2026-12-01, for discussion. Nothing built.

skillharness v0.2.1 runs one kind of skill well: the model writes one file, a command checks it and
returns images, the model looks and fixes, and a `finish` call hands the file over. That is the
shape of the unfold skill and of the chart example. Most published Agent Skills are not that shape.
This document lists the kinds that come up, what each would take, what it would change for a
manifest that exists today, and the order to do them in.

The rule for all of them: **additions only, every addition off by default.** A manifest written for
v0.2.1 must run unchanged, and the event contract (`plan`, `artifact_written`, `command_started`,
`command_finished`, `note`, `compaction_started`, `compaction_finished`, `finished`, `failed`) gains
fields but loses none. The README says the manifest may still move between minor versions; it has
not had to yet, and these changes do not need it to.

## The kinds

| Kind | Example | What the model needs that it does not have | Size |
|---|---|---|---|
| 1. Text-only skill | a writing or review skill: the answer is the `finish` summary | an optional artifact | small |
| 2. Follow-up turns | "make the figure dark", "shorter" after a run | the previous run's artifact and state as a starting point | medium |
| 3. Multi-file artifact | a small site, a package: HTML plus CSS plus data | several files, each replaced whole | medium to large |
| 4. A network tool | a research skill that fetches pages | `fetch_url` behind an allowlist | medium |
| 5. A shell command | a skill whose scripts take free arguments | a bounded command in the sandbox | medium |
| 6. MCP tools | a skill written against a Model Context Protocol server | the server's tools, filtered | medium |

### 1. Text-only skills: the artifact becomes optional

Today `artifact:` is required, `write_file` is always generated, and `finish` is refused until the
artifact exists. For a skill whose product is text, the manifest would simply omit `artifact:`.

What changes:

- `manifest.py`: `artifact` becomes optional. With it absent, no `write_file` tool, no
  `artifact_written` events, no `writes/NN/` folder, no "the artifact must exist" rule in `finish`.
- `finish`: the `summary` field is the deliverable. A manifest may raise the limit on its length or
  declare the answer as an `extra` field of type `text` so that it is typed and recorded on its own.
- Compaction: the "carry the latest artifact source" step is skipped when there is nothing to carry;
  the `pin` fields still work.
- The run folder: `result.json` holds the answer, as it already does for the summary.
- The prompt note: the paragraph that explains `write_file` is dropped when the tool is absent.

What does not change: every manifest with an `artifact:` section behaves exactly as now. Commands
are still allowed without an artifact (a command's `run` line would just not use `{artifact}`), so a
text skill can still have a checker.

Compatibility risk: low. The chart example and the unfold manifest both declare an artifact, so
the tests for them do not move; the change needs one new example (`examples/review`, no artifact,
no command) and tests that the five-tool set shrinks to three.

### 2. Follow-up turns: a run that starts from another run

The library is one prompt in, one artifact out, and `docs/plan-v1.md` says a chat loop is out of
scope. A follow-up is not a chat loop: it is a new run whose first message carries the previous
run's result, with its own budget and its own folder. The model sees "here is the file you made
and what you said about it; the user now asks for this".

What changes:

- `RunRequest` gains an optional `parent: str | None` (a run id in the same store).
- The runner, when `parent` is set, reads `parent`'s `request.json`, the artifact and `result.json`
  from the store, and builds the first user message as: the original prompt, the previous summary and
  extra fields, the artifact source as the current version (so the version stubs and the compaction's
  carried source treat it as version 1), then the new prompt. The parent's images are not loaded;
  one build gives the model fresh ones.
- `request.json` and `result.json` record the parent id; the `finished` event gains `parent`.
- The run folder of the child is complete on its own: the parent's artifact is copied in as
  `writes/00/<artifact>`.

What does not change: a request without `parent` is today's request. No history is replayed, so
the provider cache, elision and compaction see an ordinary run.

Compatibility risk: low in the library. The consumer decides what a follow-up means in its own
product (product-unfold would add a "revise" box under a finished figure).

### 3. Multi-file artifacts

The one change with real blast radius. Elision keys version stubs on the single artifact name;
compaction carries "the latest artifact source"; the run folder puts the artifact at the top level
and in `rounds/NN/` and `writes/NN/`; `must_contain` checks one file; the sandbox command gets
`{artifact}` as one path.

What it would take:

- Manifest: `artifact:` stays for the one-file case; a new `files:` section declares a set
  (`name`, optional `must_contain`, optional `required`), or a single pattern such as `src/*`.
- `write_file(name, content)` takes the name when a set is declared; names outside the set are
  refused.
- Elision: version stubs per file name; `keep_versions` applies per file.
- Compaction: carry the latest version of every file, or, above a size, only the files written since
  the last compaction and a stub for the rest.
- The run folder: top-level files by name; `rounds/NN/` and `writes/NN/` hold the whole set, or only
  the files that changed with a pointer to the last full set (to be decided; the whole set is simpler
  and the files are small).
- Commands: `{artifact}` becomes `{files}` (the folder) for a set; `{artifact}` keeps meaning the
  single file.
- `outputs` and `images` unchanged.

Compatibility risk: medium, because the code paths that handle the single artifact are shared with
elision and compaction, and a refactor to "a set of one" could change a stub's wording or a folder
path. Mitigation: extend the chart example to two files (`chart.py` and `data.csv`) in a separate
example, keep the single-file tests untouched, and ship it as its own minor release after a
measurement run.

### 4. A network tool behind an allowlist

The sandbox has no network by design; the model has no way to read the web. A research skill needs
one. The safe version is not "network on" but a library tool, run outside the sandbox, with the
manifest saying where it may go.

- Manifest: `network: {fetch: {allow: ["https://api.example.org/*", "https://*.wikipedia.org/*"],
  max_bytes: 200000, timeout: 20}}`.
- Tool: `fetch_url(url)` returns text (HTML reduced to text, or JSON as is), stored as
  `rounds/NN/fetch-NN.txt` with the usual long-text stub, so elision and `fetch_result` work on it.
- Events: `command_started` and `command_finished` with `command: fetch_url`, so a consumer's page
  shows it like any command; the URL in the event.
- Budget: fetches count as requests and against seconds; a profile may cap them (`fetches: 10`).
- The sandbox stays offline: the model cannot reach the network from a script, only through the
  tool, and only the listed hosts.

Compatibility risk: low mechanically (a tool that does not exist unless the section is present), but
it changes the security story the README tells, so the README's "no network" sentence becomes "no
network except the manifest's allowlist, through one tool, logged in the run folder".

### 5. A shell command with arguments

Some skills' scripts take free arguments (`scripts/convert.py in.md --to pdf`). The manifest's
`options` cover flags and enumerations; they do not cover a free string. Two steps short of a shell:

- `options` gain `type: string` with an optional regex and a maximum length, so a command can take
  an argument the model types. This is small and covers most cases.
- For skills that truly need it, `commands.<name>.run` may be `shell: true` with `allow:` a list of
  executables, run inside the sandbox only (never in the local backend without a flag), with the
  argv recorded in the event. A general shell tool stays out: the sandbox has no network and no
  secrets, so the damage is bounded, but a shell makes the run unreproducible and the prompt note's
  "exactly these tools" promise false.

Compatibility risk: low for the string option; the `shell` form is opt-in per command.

### 6. MCP tools

A skill written against a Model Context Protocol server (a tool server the model talks to over a
standard protocol) lists the tools it expects. Pydantic AI can mount an MCP server as a toolset, so
the mechanics are available; the question is what the manifest allows.

- Manifest: `mcp: [{server: "...", command or url, tools: [names]}]`. Only the listed tools are
  exposed; the rest of the server is not.
- Each call becomes `command_started` and `command_finished` with the tool name, and its result goes
  through the long-text and image rules, so the run folder keeps it.
- The server runs where the harness runs, not in the sandbox, with whatever credentials the
  consumer gives it. That is the consumer's security decision, and the README should say so.

Compatibility risk: low mechanically, medium in meaning: the first time the model's tools are not
all generated from the manifest. Keep it last.

## Order and releases

1. **v0.3.0: text-only skills and follow-up turns.** Both small, both additive, both widen who can
   use the library at all (most skills in the wild are text skills; every consumer wants "change
   this"). A second example skill lands with it.
2. **v0.4.0: the string option and the network tool.** Together they make a research skill
   possible. The README security section is rewritten in the same release.
3. **v0.5.0: multi-file artifacts**, on their own, with a measurement run of elision and compaction
   on the two-file example before the tag.
4. **Later, if asked for: the shell form and MCP.**

Each release keeps the pydantic-ai floor at `>=2.63.0` unless a feature needs more, and
product-unfold moves only when its pinned tag is bumped.

## What this does not cover

Interactive browser skills (the model drives a page) need a different runner and are out of scope.
So are skills that run for hours or need a human mid-run; those are a different product. The
service around the library is a separate proposal, `docs/proposal-service.md`.

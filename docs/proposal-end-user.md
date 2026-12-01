# Proposal: the non-technical user

Status: draft, 2026-12-01, for discussion. Nothing built. Follows `docs/proposal-service.md`
(the service) and `docs/proposal-skill-kinds.md` (text-only skills, follow-up turns and the rest).

## Who this is for

Someone who built a skill with an AI: a folder with a `SKILL.md`, maybe a few scripts, written in
Claude Code or claude.ai. They have no terminal habit, probably no provider API key and no hosting
account. They want to upload the folder, type a prompt, and watch the skill work behind a page that
they can show someone.

The developer the service proposal addresses connects a front end to an API. This person has no
front end, no API key and no manifest. Everything below exists to remove those three.

## v1: a text-only skill, a page, three free runs

The smallest slice that gives this person their moment:

1. **Upload.** Drag a folder or a zip onto the page, or paste a GitHub link. The service keeps the
   folder at a hash, as it does now for the chart example.
2. **Accept only text-only skills at first.** A `SKILL.md` with references and no scripts. For
   these the manifest is nearly empty (no artifact, no commands, the readable globs filled from the
   folder, one profile), so there is nothing to confirm and no sandbox image to build. This needs
   item 1 of the skill-kinds proposal, the optional artifact, which the library wants anyway.
3. **A page generated for the skill.** The skill's name and description from its frontmatter, a
   prompt box, one profile, a progress line in words while the run goes, the answer when it ends, a
   link to share the result.
4. **Three free runs**, on our provider key, capped by the profile (one request budget, a dollar cap
   in cents). After three, a sign-in and a plan.
5. **The run told as a story.** Under the answer, a plain-words account built from the event stream:
   "It read your instructions and the two reference files, wrote the answer, handed over." For a
   skill with a checker later: "ran your checker, saw the title was cut off, fixed it."

Time from upload to first answer: under a minute. Nothing to install, nothing to configure, no key
to paste. If people do this and come back, the rest of this document is worth building. If they do
not, the cost was one library feature and one page.

What v1 deliberately leaves out: scripts, images, sandboxes, follow-up turns, custom pages, API
access. A skill with scripts is accepted but told "v1 runs the instructions only; the scripts are
coming", so the person still sees something.

## After v1: the pieces, in the order the person meets them

### 1. The manifest written for them

Everything the library does hangs on `harness.yaml`, and that file is a developer artifact. Two
ways to close the gap, and both are worth doing:

- **Inference on upload.** A model reads the `SKILL.md` and the scripts and drafts the manifest:
  the file the skill produces, the script that checks it, the flags the script takes (from its
  argument parser or usage text), the images it writes, what it needs installed (from `package.json`,
  imports, apt names in comments). The draft is shown as questions, not YAML: "Your skill makes one
  file called figure.js. Right?" "Your build script takes a screenshot. Should the model look at it?"
  The confirmed answers become the manifest; the person never sees it unless they ask.
- **A skill for writing manifests.** A published skill, `skillharness-manifest`, that any AI can
  use to turn a skill folder into a `harness.yaml`, with the spec and the chart example inside it.
  The person built their skill with an AI; the same AI can write the manifest when inference gets it
  wrong, and the result is a file they upload with the skill.

### 2. The sandbox from the scripts

For a skill with scripts, the service builds the sandbox image from the inferred `sandbox` section,
as `deploy modal` would, then runs one trial build. A failure comes back in plain words ("your
build script needs a program called chromium that is not installed") with the manifest skill as the
fallback. Images are built once per skill hash and reused.

### 3. Someone else's keys, so metered billing

This person will not create a provider API key and paste it in. The service holds the provider keys
and charges per run, with the free runs first. Bring-your-own-key, right for developers, is wrong
here. That makes billing part of this product from the start, not a later tier: plans or a per-run
price, Stripe, caps per account on runs, sandbox minutes and stored bytes, and an abuse budget,
because prompt abuse on our keys costs us.

### 4. The page, in full

The v1 page grows with the manifest: dropdowns from the manifest's variables and profiles, the
artifact rendered as a page or image when it is one, the command results shown as they land, a
history per account, a public link per result, and a "revise" box once follow-up turns exist
(skill-kinds item 2). Optionally a custom name and colours, so the page can be shown as theirs.

### 5. Accounts, ownership and limits

Sign-in, skill ownership, run ownership, per-account caps enforced before a run starts. The first
database the project has: accounts, skills at their hashes, runs, usage, plans. The run folders stay
in the store; the database indexes them.

### 6. Explaining the run

The story under the answer (v1 item 5) becomes a transcript view: each step in words, the files it
touched as links, the images it looked at, what it cost. It is what makes the person trust the skill
and improve it; the run folder already holds all of it.

## What the library needs before any of this

| Need | Where it is proposed |
|---|---|
| Text-only skills (optional artifact) | skill-kinds, item 1 |
| The service: run, stream, files, skill list | service proposal, part 1 |
| Skill upload and image builds on Modal | service proposal, part 2 |
| Follow-up turns | skill-kinds, item 2 |
| Manifest inference and the manifest skill | new, this document |
| Accounts, billing, limits | new, this document |

## Sizing, honestly

The library side is weeks: text-only skills, the service, the manifest skill, inference. The
product side is the bulk and is months for one person: accounts, billing, upload and image builds,
the generic page, abuse controls, support. The running cost is per run (model and sandbox, cents to
dollars depending on the profile) plus fixed costs for the database, authentication and payments.

v1 avoids almost all of that: no scripts, no images, no billing beyond a counter of free runs, one
page. It is the cheapest test of whether this person exists in numbers.

## Open questions

1. Where the free runs' cost sits: a fixed monthly budget, stopped when spent.
2. Whether a skill with scripts is accepted in v1 as instructions-only (proposed above) or refused
   until the script path exists.
3. Whether the page is a separate product name or skillharness itself with a hosted mode.
4. Who moderates uploaded skills and public result links.

# Measurements

Each context-management step is measured on the same eval prompt as the plain loop. The prompt is
the unfold skill's "seasons" eval: *"I teach grade 6 science. Make me an interactive figure for
tomorrow's lesson on why summer is hotter than winter. I've got about 10 minutes before my next
class."*, level grades 5-8, profile `deep` (8 builds, 10 minutes, $4 cap), model `claude-opus-5-5`.
The transcripts and results are in `docs/measurements/seasons-deep/`.

## Elision (2026-10-30)

Three runs. The baseline ran through the product's Modal path on library v0.1.0; the other two ran
through the library's command line on a laptop (same model, same skill hash, the build on local
Chrome), so the model numbers compare and the wall time does not.

| | Baseline, plain loop | Elision, automatic cache breakpoint only | Elision with the explicit cache point |
|---|---|---|---|
| Builds / requests | 2 / 5 | 4 / 6 | 4 / 6 |
| Input tokens per request | 10.7k, 15.6k, 32.1k, 48.4k, 49.6k | 11.0k, 13.2k, 23.2k, 28.3k, 35.0k, 30.8k | 11.0k, 14.6k, 30.6k, 40.6k, 37.8k, 38.6k |
| of which cache reads | 0, 10.7k, 15.6k, 32.1k, 48.4k | 0, 11.0k, 13.2k, 13.2k, 13.2k, 13.2k | 0, 11.0k, 14.6k, 14.6k, 23.8k, 25.8k |
| Output tokens | 19.7k | 21.6k | 30.9k |
| Elided | none | 7 images, 3 versions | 7 images, 3 versions |
| `fetch_result` calls | n/a | 0 | 0 |
| Model cost | $0.66 | $0.83 | $1.05 |
| Figure | fine | fine | fine |

What the numbers say:

1. **Elision removes what it should.** In the final request of the third run, the stubs stand in
   for about 13k image tokens and 6.5k tokens of superseded source (Anthropic's image rule, the long
   side scaled to 1568 px, then width x height / 750). The model never asked for any of it back,
   and the four-build figures are as good as the two-build baseline's.
2. **The cache point is not optional.** With only the provider's automatic breakpoint, the cache
   read stalled at 13k tokens from the third request on: the automatic breakpoint sits at the end
   of the previous request, inside the turn that is rewritten next, and a version stub rewrites a
   `write_file` call deep in the prefix. With one explicit cache point at the end of the last stable
   request the read grows again turn by turn, one request behind the history. The one-step stall at
   request 4 is expected: the first stub lands before anything the explicit point has covered yet.
3. **At this depth the dollar effect is noise.** Re-sent history is billed as cache reads at
   $0.20 per million tokens, so the 19k tokens elision kept out of the final request were worth
   about half a cent per request. What moves the bill is output tokens ($20 per million; the three
   runs wrote 19.7k, 21.6k and 30.9k of them, which is the model's choice from one run to the next)
   and the fresh tokens of each turn, which both loops pay. The cost column therefore tracks how
   many builds the model chose, not elision. Elision earns its keep on long runs, where it keeps the
   history bounded (an advanced run with 10 builds and 8 images each would otherwise carry about
   150k image tokens by the end), and as the foundation for `fetch_result` and compaction.

## Compaction (2026-10-31)

Compaction never fires on this skill at the real budget (the 1M window), so the run below used a
manifest copy with `budget_tokens: 36000` to force it: at 75% the threshold is 27k tokens, which the
seasons run crosses after its third request. Same prompt, model, profile and command line as the
elision runs; the compactor was `claude-sonnet-5-5`.

| | Elision with the explicit cache point | Elision + one forced compaction |
|---|---|---|
| Builds / requests | 4 / 6 | 3 / 6 |
| Compaction | none | after request 5, at 39.5k tokens used: 4 turns folded, 1 kept, 10.4 s, $0.029 |
| Request after it | n/a | 17.0k input (11.1k cache read: the instructions and tools; 5.9k written) |
| Estimate the event carried | n/a | 32.1k with the first formula; 18.1k with the ratio formula now in use |
| Output tokens | 30.9k | 21.9k |
| Model cost | $1.05 | $0.86 (compactor included) |
| Figure | fine | fine, all six rungs |

What happened, from `docs/measurements/seasons-deep/compaction-36k-*`:

1. **The fold worked and the run finished from it.** The summary (`compaction-36k-compaction-01.json`)
   carried the plan, the eleven store keys of the folded turns, the full current `figure.js` (its
   `write_file` call was in the folded part) and a correct picture of the state: three builds passed,
   the constants and formulas by name, four open questions. The model's next request was `finish`
   with a correct hand-over. One slip: the compactor called the latest version "version 4" when it
   was 3; the compactor now sees each source labelled with its version number.
2. **The timing rule has a gap that is now closed.** The compaction fired after a text-only response
   (the model wrote its hand-over as prose, and the framework answered with a retry-feedback message
   asking for a tool call). The "retry pending" rule only knew the older retry-prompt part; it now
   defers on both. The `sequences` rule did not come into play: at this depth the model calls
   `write_file` and `build` in the same response, so the pair is never split anyway.
3. **The cost of a compaction is the compactor plus one cache miss.** $0.029 for the Sonnet call
   (7.8k in, 1.4k out) and about $0.03 for re-writing the 5.9k-token prefix that the new first
   message invalidated. The run as a whole cost less than the elision run because the model wrote
   fewer output tokens (three builds against four), not because of the compaction.
4. **Two measurement gaps, both fixed.** The transcript's per-request series was read off the final
   history, which after a compaction no longer holds the folded responses (this run kept two of its
   six rows); the runner now records every request as it happens. And the `tokens_after` estimate was
   far off (32.1k against the real 17.0k) because characters / 4 undercounts code and Markdown; it is
   now a ratio against the reported count above the fixed base of instructions and tools, which
   gives 18.1k for this run. The folded turns are also kept, as `context/compaction-NN-folded.json`.

A second forced run with `budget_tokens: 30000`, meant to fold in the middle of the work, first did
not compact at all (`compaction-30k-attempt-*`): 3 builds, 6 requests, inputs 11.1k, 15.9k, 29.6k,
39.4k, 35.2k, 36.0k, cache reads 0, 11.1k, 15.9k, 15.9k, 23.2k, 35.2k, $0.76, figure fine. The
threshold was crossed before request 4, but the `sequences` rule deferred every time: it treated any
turn that called `write_file` as having opened the pair, and this model calls `write_file` and
`build` in the same response, so every turn looked open. The rule now reads the turn's calls in
order and counts a pair as closed when the second tool follows the first in the same turn. The run
stands as a fourth elision data point: with the explicit cache point the read again grows turn by
turn, and the cost again follows the output tokens (20.3k).

### The mid-work fold (2026-10-31, `compaction-30k-*`)

Rerun with the fixed rule, the fold fired where it was meant to: after request 3, with the second
build just done and six builds left. That run (`compaction-30k-*`) showed a problem in the
compactor's prompt, described under 2 below; the run after the fix is `compaction-30k-fixed-*`.

| | Forced compaction, 36k | Mid-work compaction, 30k | Mid-work compaction, 30k, compactor sees the tail |
|---|---|---|---|
| Builds / requests | 3 / 6 | 2 / 4 | 3 / 5 |
| Input tokens per request | only the last two recorded (gap 4 above): 38.8k, 17.0k | 11.1k, 16.0k, 29.7k, 27.6k | 11.1k, 16.0k, 31.0k, 29.9k, 25.8k |
| of which cache reads | 24.5k, 11.1k | 0, 11.1k, 16.0k, 11.1k | 0, 11.1k, 16.0k, 11.1k, 12.6k |
| Compaction | after request 5, 39.5k used: 4 folded, 1 kept, 10.4 s, $0.029 | after request 3, 40.2k used: 2 folded, 1 kept, 13.3 s, $0.044 | after request 3, 42.9k used: 2 folded, 1 kept, 10.3 s, $0.029 |
| Estimate the event carried | 18.1k (real 17.0k) | 34.8k (real 27.6k) | 37.0k (real 29.9k) |
| What the model did next | `finish` | `finish` | reviewed the round 2 shots, one more write and build, then `finish` |
| Output tokens | 21.9k | 15.2k | 22.4k |
| Model cost | $0.86 | $0.59 | $0.80 (compactor included in all three) |
| Figure | fine, all six rungs | fine, all six rungs; small text on the phone shot, noted by the model | fine, all six rungs |

What happened:

1. **The mechanics held.** 40.2k used is request 3 as reported (29.7k in, 3.8k out) plus the
   estimate of round 2's four images and log. The middle was turns 1 and 2 (the reference reads, the
   first write and build); the tail was turn 3 with the current source, so nothing was carried. The
   next request read 11.1k from cache (instructions and tools) and wrote 16.5k: the cache miss cost
   about $0.08, the compactor $0.044 (13.0k in, 1.8k out), so this compaction cost about $0.12.
2. **The summary described a stale state and told the model to hurry.** The compactor saw only the
   folded turns, so it wrote "version 1 ... run 1 of 8 used" while the tail showed version 2 and
   run 2, said the model had not looked at the first screenshot (it had; the reaction was in the
   tail), and ended its `next_action` with "give the teacher the finished figure ... Keep it quick",
   an echo of the user's "10 minutes before my next class". The 36k summary ended the same way
   ("Work quickly"). In both runs the model's next request was `finish`. Two fixes: the compactor now
   reads the kept turns too, as context it must not summarise, and is told not to advise on pace or
   on finishing; and the summary message opens with the service's own count of runs and seconds
   used, so the fold is not read as a signal to wrap up. Run again with that prompt, the summary
   matched the tail (version 3, run 2 of 8, the four round-2 shots named as the thing to review
   next, the model's own constants under identifiers), and the model went on: it reviewed the
   screenshots, made a third build and finished from it. One run each way is not proof, but the
   mechanism was visible in the summaries and is gone from the third one.
3. **The estimate runs about a quarter high on a mid-work fold** (34.8k against 27.6k, then 37.0k
   against 29.9k): the ratio formula scales the whole non-base part by the character ratio, and the
   tail here is mostly images, which the estimate counts at the provider's rule but the history's
   reported count did not yet include. It is an estimate for the event stream, not a bill; the
   reported numbers are in the transcript. The cost of a mid-work compaction came out at about $0.11
   to $0.12 both times: the compactor call plus the cache miss on the request after it.

Not measured yet: the advanced profile, where the elision saving should be visible in the cost
line; the OpenAI models, which cache by prefix on their own; a run long enough for two compactions,
where the first summary is folded into the second.

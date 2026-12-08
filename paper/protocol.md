# Study protocol: small local models as code executors under a frontier architect

Status: draft, fixed before the main runs. Changes after the pilot are listed at the end with
their reasons; nothing is changed after main-run data exists.

## Question

On a 16 GB laptop, how much of a real coding task can a small local model carry when a frontier
model plans and reviews each step, and is that cheaper or better than letting the frontier model
write the code itself?

## Hypotheses (stated before data)

- **H1 (quality).** The hidden-test pass rate of the architects-only control is at least that of
  every local-model arm: the local model saves frontier usage, not quality.
- **H2 (offload).** In every local arm, more than half of the accepted code (lines changed) is
  written by the local model, but more than half of the local model's time goes on attempts that
  are thrown away.
- **H3 (architecture).** The mixture-of-experts coder (about 2.5B active parameters) finishes more
  steps within the time budget than the dense models of similar memory footprint, at no lower
  pass rate.

## Design

- **Repository.** BeastBorn, a Godot 4 game in GDScript (about 485 files, 67 test scripts), private
  until the study: GDScript is rare in training data, and this code cannot have been seen. One
  frozen commit (the snapshot) is released with the paper.
- **Tasks.** A fixed suite of 4 to 6 feature tasks of graded difficulty, written as a user would
  queue them, each with the steps left for the architect to plan. Fixed before the pilot.
- **Hidden acceptance tests.** For each task, Godot test scripts written before any run, never
  shown to any model, copied onto each run's final branch only for scoring. A task passes when
  all its hidden tests pass. Existing tests that newly fail are counted as regressions.
- **Arms.**
  1. Gemma 4 12B (dense, general).
  2. Qwen3.5 9B (dense, general).
  3. Mellum2.1-12B-A2.5B (mixture of experts, code-specialised), subject to the pilot.
  4. Architects only (control): no local model; the architect writes every change.
- **Fixed across arms.** Architect: OpenAI Codex, one CLI version, recorded. Hardware: one Apple
  M6 Mac with 16 GB, on mains power, nothing else running. LM Studio, one model loaded at a time,
  64K context. Aider in search-and-replace (diff) edit format. Attempts per step: 5 local then 2
  architect-written (control: architect-written only); a failed written attempt stays with the
  same architect. Executor timeout per attempt, run time budget per run, temperature: set after
  the pilot and recorded in the experiment plan.
- **Repeats and order.** 3 runs per arm. Runs are ordered by blocked randomisation from a
  recorded seed: each block runs every arm once in shuffled order, so time of night, thermal
  state and run order cannot favour an arm. Each run starts from the snapshot on its own branch.
- **Isolation.** Runs happen in a separate NightShift home with its own clone, queue and
  settings. Nothing is pushed.

## Measures

Primary: **hidden-test pass rate** per run (tasks passed / tasks).

Secondary, all recorded by NightShift per run:
- steps completed within budget; regressions;
- local share: lines changed in accepted attempts written by the local model / all such lines;
- time split: local work kept, local attempts thrown away, architect planning and review,
  architect writing, checks;
- attempts, first-pass rate, architect calls (a proxy for frontier usage), wall time;
- local tokens per second; energy where measured.

## Analysis plan

- Per arm: mean and range of the primary measure over the 3 runs, with a bootstrap 95% interval
  over runs; per-task pass counts (out of 3) shown as a task x arm table.
- H1: compare each local arm with the control, task by task (paired by task); report the
  differences and their intervals. With 3 runs per arm the study is powered only for large
  effects; small differences are reported as inconclusive, not as equal.
- H2: per local arm, the share of accepted lines and the share of local time thrown away, against
  the 50% thresholds.
- H3: steps completed and pass rate of arm 3 against arms 1 and 2.
- No runs are excluded except for infrastructure failures unrelated to the arm (power loss,
  machine crash), which are rerun at the end of the order and reported.

## Threats to validity

- One repository, one language, one machine: results may not transfer.
- The architect is itself stochastic and versioned; its version is pinned and recorded, and its
  calls are counted.
- Vendor-reported model scores motivate the arm choice only; nothing in the analysis relies on them.
- The author built the harness (NightShift); the harness, suite, hidden tests, raw results and
  analysis scripts are released.
- Writing assistance: the protocol, harness and paper drafts were prepared with an AI assistant
  (Claude). Claude Code is not an arm or the architect in this study.

## Pilot

One task, one run per arm, before the main runs: confirms each model loads and works with Aider,
and calibrates the executor timeout and run budget so the slowest arm can finish the suite.
Pilot data is reported separately and not pooled.

## Changes after the pilot

(none yet)

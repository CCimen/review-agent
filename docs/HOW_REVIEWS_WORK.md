---
sidebar_label: How reviews work
slug: /how-reviews-work
title: How reviews work
description: What happens between a /review comment and the published review, and which parts are code and which are the model.
status: current
last_verified: 2026-11-17
---

# How reviews work

The model reads code and proposes findings. Everything else is ordinary code:
who may request a review, which commits are reviewed, what is stored, and what
is written to GitHub.

![Review lifecycle: admission stores the signed delivery; the App worker authorizes it through the private GitHub gateway and queues a job; the review worker starts a Hermes session in which the model reads source and the review tools record findings; the publisher rechecks both commits and posts the review. PostgreSQL holds each handoff. The figure shows a review that fits one job.](../website/static/img/review-lifecycle.svg)

A [large review](#5-large-pull-requests) can split into several jobs. A
feedback command stops at the App worker, which stores valid feedback and
acknowledges the comment through the gateway; no model runs.

## 1. Request and admission

1. Someone posts `/review` as a new top-level comment on a pull request.
2. GitHub sends the event to the admission service, which verifies the webhook
   signature and stores the delivery in PostgreSQL before answering.
3. A background worker checks the delivery through the private GitHub gateway:
   - the repository belongs to an approved installation and is enabled, or the
     installation is approved for automatic activation
     ([GitHub App setup](./GITHUB_APP_PILOT.md));
   - the commenter has current `write` or `admin` permission, or a requester
     grant in the console;
   - the pull request is open and its branch is in the same repository.
4. The run is stored with the pull request's base and head commit, and a job is
   queued.

A rejected request never reaches the model.

## 2. The reviewed snapshot

A review covers exactly one base commit and one head commit. File content is
read at those commits. The tools that read the pull request's files and diffs,
record findings, and deliver the review compare the live pull request with
those commits: if the head or base moved, the run ends as superseded; if the
pull request closed, the run stops. A new `/review` starts a fresh run on the
new commits.

If the repository has a `.review-agent/` package, code reads its instructions,
indexed context files, and accepted design decisions from the base commit and
stores them once per run. The reviewer receives them as untrusted input: they
can focus the review but cannot change tools, authorization, or publication.
See [Repository context](./REPOSITORY_CONTEXT.md).

## 3. What the reviewer can do

A review worker claims the job and sends one request to the model through
Hermes. The model session has only these tools:

| Tool | Purpose |
| --- | --- |
| `review_agent_begin` | Start the run; returns the overview, changed-file count, and repository guidance |
| `review_agent_pr_files` | Page through the changed-file list |
| `review_agent_pr_diff` | Read diffs, one path or a batch of paths |
| `review_agent_pr_file` | Read a file at the reviewed base or head commit |
| `review_agent_java_guidance` | Load the Java companion when Java code is in scope |
| `review_agent_related_code` | Query the optional [code graph](./CODE_GRAPH.md) |
| `review_agent_memory_context` | Read path history and prior findings for this pull request |
| `review_agent_memory_record` | Record findings for this run |
| `review_agent_part_report` | Read part reports in the final session of a split review |
| `review_agent_deliver` | Freeze the review for publication |

Documentation reviews use four separate tools (`review_agent_docs_begin`,
`_scope`, `_file`, `_deliver`); see [Documentation review](./DOCUMENTATION_REVIEW.md).

The session has no shell, file system, browser, web access, delegation, or
GitHub write tool. It never sees the App private key or an installation token.

For code review, `review_agent_memory_context` normally returns both recent
path history and prior PR findings. Use `scope: paths` with one or more file
paths for path history alone. Part jobs receive only this history.
The final session uses `scope: prior`
with `paths: []` to recheck previous findings once across the PR. If a
result has a non-null `next_cursor`, pass it as `cursor` with the same
arguments. Pages never split a finding. If a single item cannot fit, an
`oversized_entry` marker identifies it and the next page continues past it.
Request fewer paths or read prior findings separately. Unverified findings
stay `not_checked`. A change to the result invalidates the cursor so the
reviewer can restart with current evidence.

## 4. The review

The review procedure is a prompt, shipped in the deployment profile. It asks
the reviewer to work in two passes inside the same session:

1. **Find candidates.** Read the diff and the surrounding code and collect
   plausible problems the pull request introduces: correctness, security,
   reliability, maintainability, and clarity.
2. **Try to disprove them.** Check each candidate against callers, tests,
   guards, and invariants, and drop what does not hold.

Security checks follow guidance adapted from
[Cloudflare's security-audit skill](https://github.com/cloudflare/security-audit-skill):
trace untrusted input across real trust boundaries and look for the control
that already prevents the problem. This is source review of one pull request,
not a full security audit.

The two passes are instructions to the model inside one session. Code does not
run a second model and cannot verify the model's reasoning. A failed attempt
can be retried, which starts a new session. What code does enforce on every
recorded finding:

- the finding is on a path changed by the pull request and is marked as
  introduced by the diff;
- it has a valid rule, category, severity, line, and fingerprint;
- confidence is at least 0.85;
- the model's publication score is at least 8 for Critical and High, and at
  least 7 for Medium and Low;
- a finding the team has marked false positive or intentional is suppressed
  while the same code context remains and the decision has not expired;
- two findings with identical path, evidence, impact, and fix text cannot both
  be published, and a finding the reviewer grouped under another as the same
  root cause is not published separately. Code does not recognize one defect
  described in different words; grouping those is the reviewer's task.

### Context and retrieval

By default the reviewer sees only the diff and the files it asks for. Nothing
in Review Agent reranks findings or context.

- Findings appear in a fixed order: severity, then score.
- Earlier findings are fetched by exact path, newest first.
- The optional [code graph](./CODE_GRAPH.md) is a retrieval path. It answers
  structural queries (callers, callees, references, tests) and, when OpenAI
  embeddings are enabled, a combined keyword and embedding search from the
  upstream [code-review-graph](https://github.com/tirth8205/code-review-graph)
  library. Each query returns at most ten locations in the order that library
  ranks them. Review Agent adds no ranking of its own, and the reviewer must
  read the source before using a result.

## 5. Large pull requests

For changes beyond GitHub's 3,000-file list, the App gateway can obtain the
diff directly from Git for up to 20,000 files. It compares the pull request's
merge base to the reviewed head, including moves with edits. If the
[comparison limits](./OPERATIONS.md#temporary-git-comparisons) prevent a full
inventory, the review reports the gap. Getting the inventory alone gives no
credit for reading a diff.

Diffs are paged, so a single large file does not block the review. Code splits
the review when the changed files, not counting any file whose own diff is
larger than the largest part, are together larger than that part
([sizes](./OPERATIONS.md#split-reviews)):

1. The model's context window sets the size of each part. Files are packed in
   path order. When all files fit, the planner can use spare room to keep
   a Python module with a caller that imports it. It looks for direct
   `from … import` lines in the patches, including hunk headers. This adds
   no file requests and does not change the number of parts or the checks
   for unread files. If the changes need more than twelve parts, the planner
   adds jobs as far as the final session's report budget allows, up to 60
   parts. The same concurrency limits apply. If files still do not fit, it tries
   putting [migration and infrastructure paths](./OPERATIONS.md#split-reviews)
   first. The planner fills gaps in each arrangement with smaller files
   before comparing them. It switches only if the new plan keeps every
   migration and infrastructure file that already fit, adds at least one
   more of those files and assigns at least as many files overall.
2. Each part runs as its own job and session. A part cannot report while a diff
   assigned to it is unread or only partly read; a diff GitHub cannot provide
   is recorded as unavailable.
3. A final session reads every part report, checks the candidates against the
   code, removes duplicates, and delivers one review. It cannot deliver before
   it has read all reports.

A split review costs the first session that registers the files and splits the
review, one session per part, and the final one, and takes correspondingly
longer. In a split review, files that cannot fit in any part
remain unassigned. Once all reports are in, the delivery tool asks the final
session to check any unseen diffs in a fully registered file list. If that
pass leaves gaps, the review reports incomplete coverage.
**Coverage details** shows totals and a sample of paths.
When the other files fit in one part, a single session pages through the
large file as far as it gets. A diff it does not finish counts as incomplete
coverage.

## 6. Coverage

Code records which diffs the tools actually returned. A path counts as covered
only when its whole diff has been returned. If GitHub's limits or a size guard
prevents that, the review says coverage is incomplete instead of reporting a
clean result. Coverage describes what was read, not how well it was understood.

## 7. Publication

`review_agent_deliver` freezes the review as rows in PostgreSQL. A separate
publisher process writes it to GitHub:

- Before it writes each part of the review, it confirms that the pull request
  is still open with the reviewed base and head commits; otherwise it stops and
  marks the publication stale. A push that lands between that check and the
  write is not seen, and a comment GitHub already accepted stays visible; see
  [failure codes](./OPERATIONS.md#failure-codes).
- Stored findings are rendered into a summary comment, split into continuation
  comments when long.
- Up to twelve small, self-contained fixes are posted as native GitHub
  suggestions, and only when the target lines still match.
- Each written comment carries a marker. If the publisher stops after GitHub
  accepted a write, it finds the existing comment instead of posting a duplicate.

## 8. Re-reviews and feedback

Each finding gets a short reference such as `F2`, stable within the pull
request. A later review re-checks earlier findings and reports each as
resolved, still present, returned, or not checked.

Maintainers with `write` or `admin` permission can answer a finding in a new
comment:

```text
/review false-positive F2 because <what disproves it>
/review intentional F2 ADR-0007 because <why the accepted decision requires it>
/review feedback scope F2 because <why it is outside this PR>
/review feedback missed because <what was missed and where>
```

`false-positive` and `intentional` suppress that finding while the same code
context remains and the decision has not expired (180 days for a comment);
`intentional` also requires the named decision to be accepted in the
repository. The two `feedback` commands record evidence for operators.
No command changes prompts or policy on its own. See
[Feedback and design decisions](./FEEDBACK_AND_DECISIONS.md).

## 9. Durability

Jobs, runs, findings, and publications live in PostgreSQL. Workers and
publishers hold leases with a generation number; a process that loses its lease
cannot write. Both can run in several replicas. An interrupted review does not
continue its model session: its job is claimed again under a new lease and
starts a new session, until the job's attempt budget
(`REVIEW_AGENT_JOB_MAX_ATTEMPTS`) is used up; parts of a split review that
already reported are kept. The final session reads their reports under its
live lease, without rechecking the GitHub snapshot. An interrupted publication continues from its stored parts. See [Operations](./OPERATIONS.md).

## Limits

- Reviews are advisory. They do not block merging.
- No code from the pull request is executed, and no tests are run.
- It is not a dependency or CVE scanner and does not replace CodeQL,
  Dependabot, tests, or type checks.
- It reviews the pull request, not the whole repository.
- Pull requests from forks are not reviewed.
- Code review starts only on `/review`. Only documentation review can run
  automatically.

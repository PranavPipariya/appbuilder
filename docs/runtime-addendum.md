# Addendum: Harness Runtime Mechanics

> **Addendum to the Part 1 Design Brief.** The brief specifies *what* the harness enforces (intent, verification, gates). This addendum covers the runtime machinery that makes the agent loop work over long runs: loops, context, concurrency, failures, processes and observability.
>
> **How to use it:** for each mechanism, first check whether deepagents or LangChain already provides it (**Inherited**), set it up for this harness (**Configure**), or write it yourself (**Build**). Every mechanism needs a test that shows it works *and* that it doesn't break our own verification loop. Facts were checked on 7 Dec 2026. Re-check them against the versions you pin in Phase 0.
>
> **Not exhaustive by design.** When traces show a failure that nothing here covers, add a mechanism *and* an eval case for it.

---

## Summary

| # | Mechanism | Status | Phase |
|---|---|---|---|
| 1 | Loop / no-progress detection | **Build** | 3 |
| 2 | Step, turn and cost budgets | Inherited + Configure | 1 |
| 3 | Premature-stop prevention | Build (= DoneGate) | 4 |
| 4 | Retries, backoff, model fallback | Inherited + Configure | 1 |
| 5 | Errors returned to the model as observations | Configure | 1 |
| 6 | Timeouts and process-tree kill | **Build** | 3 |
| 7 | Cancel, interrupt, steering, dangling tool calls | Inherited + Build | 1 |
| 8 | Context compression | **Inherited** + Configure | 0 (test), 2 |
| 9 | Tool output shaping at the source | **Build** | 3–4 |
| 10 | Prompt-cache layout | Configure | 1–2 |
| 11 | Subagent return contracts | Configure | 2–4 |
| 12 | Per-role tool sets | Configure | 2 |
| 13 | Project memory (conventions file) | Inherited + Configure | 3 |
| 14 | Parallel tool-call concurrency control | **Build** | 3 |
| 15 | Edit-tool robustness and post-edit hooks | Build | 3 |
| 16 | Tool schema and description quality | Configure | ongoing |
| 17 | Sandbox resource limits | Build | 3 |
| 18 | Background process supervision | **Build** | 3 |
| 19 | Journal for side-effecting operations (crash-safe replay) | **Build** | 8 |
| 20 | Tracing and observability | **Build** | 1 |
| 21 | Secret redaction | Build | 1 |
| 22 | Structured-output validation and repair | Inherited + Configure | 4 |
| 23 | Per-model and per-role settings | Configure | 1 |
| 24 | Rate limits and provider failover | Inherited + Configure | 1 |

---

## Loop control

### 1. Loop / no-progress detection (Build)
- **Not built in.** People on LangChain's forum write their own and have asked for an official version.
- **The naive version breaks us.** "Same tool + same args + same result → stop" also flags legitimate verification, which deliberately repeats calls. Our harness reruns checks constantly, so this rule would kill the verify loop ([forum](https://forum.langchain.com/t/loop-prevention-in-deep-agents-with-repeated-tool-calls/4034)).
- **Reference design (OpenDev, [arXiv 2603.05344](https://arxiv.org/pdf/2603.05344)):**
  - Fingerprint each call as a hash of the tool name and its arguments, tracked over a sliding window of the last 20.
  - At 3 repeats, inject a warning and skip that execution.
  - If it repeats after the warning, pause for the human to allow or break.
- **Our version is progress-aware.** A repeat counts as a loop only when **(tool, normalized args, result hash, workspace hash)** all repeat. The workspace hash is the git tree hash plus the ledger version. Repeats that change state, and polling or verification tools, are exempt.
- **Two more detectors:**
  - **Edit churn:** the same file edited N times with no progress at the gate → nudge, then escalate.
  - **Fix oscillation:** a check flipping between pass and fail across attempts (fixing A breaks B, fixing B breaks A) → escalate to the user with both criteria. This feeds into the brief's §6.9.
- **Escalation ladder:** warning in context → forced change of strategy (re-read the failing evidence, re-plan) → ask the user.
- **Test:** scripted loops (identical failing edit, polling a slow server, re-running the same check after a fix) must produce *no false positives* on legitimate repeats and *catch* the real loop within the window. Log loops caught and false positives as metrics.

### 2. Budgets (Inherited + Configure)
- `ModelCallLimitMiddleware` and `ToolCallLimitMiddleware` are built-in backstops. Set them per run and per thread, per subagent.
- Our CostMeter cap is the primary budget. These limits are the safety net.
- Exiting at a limit means a clean stop with a status report, never a silent end.

### 3. Premature-stop prevention (Build, already in the brief as DoneGate)
- Agents end turns with confident summaries without having verified anything. LangChain found agents don't naturally enter a build→verify loop and added hooks that stop them ending early ([LangChain](https://blog.langchain.com/improving-deep-agents-with-harness-engineering)).
- DoneGate (brief §6.4) is our version. Make sure it also catches a **message with no tool calls** that claims completion.

### 4. Retries, backoff, model fallback (Inherited + Configure)
- Built in: `ModelRetryMiddleware`, `ToolRetryMiddleware`, `ModelFallbackMiddleware`, plus refusal handling. Order matters: refusal handling goes after the fallback, so the fallback catches the error and retries on the next model ([docs](https://docs.langchain.com/oss/python/langchain/middleware/built-in)).
- **Only retry idempotent tools.** Never auto-retry deploy, provisioning, migrations, or anything that sends money or email. Those go through the operation journal (#19).

### 5. Errors as observations (Configure)
- Tool failures come back as tool messages that tell the model what to do next: what failed, the key lines of stderr, the path to the full log, and a suggested next step. Never raw stack dumps.
- An error must never end the run. Use the built-in tool-error middleware composed with retry, which the docs describe.

### 6. Timeouts and process-tree kill (Build)
- Every `execute` gets a timeout. On timeout, kill the **whole process tree inside the container** and return a structured result ("timed out after Ns; last 40 lines; full log at …").
- Long-lived processes (dev server, worker, `stripe-cli`) are **never** started through `execute`. See #18.

### 7. Cancel, interrupt, steering, dangling tool calls (Inherited + Build)
- deepagents includes a middleware that patches tool calls left dangling when a run is interrupted mid-call. Keep it, and test Esc during a tool call.
- **Build:** cancellation leaves the workspace consistent (abort, then `git status`, then reconcile). Steering messages are queued and injected only between tool calls ("safe points").
- **Test:** Esc during a build, during a running check, and during an approval prompt; resume afterwards; the ledger and git state must still be consistent.

---

## Context

### 8. Context compression (Inherited + Configure)
**Built into every `create_deep_agent`** ([docs](https://docs.langchain.com/oss/python/deepagents/context-engineering), [LangChain](https://blog.langchain.com/context-management-for-deepagents)):
- Tool results over about 20,000 tokens are written to the filesystem and replaced by a path plus a 10-line preview.
- Once context passes 85% of the window, old write/edit arguments are replaced by pointers to the files on disk.
- When nothing else can be offloaded, the history is summarized, and the full original messages are kept on disk.

**Our additions:**
- Anything that must survive (ledger, scope, gate status, open questions) is **injected on every call** (brief §4.7), never left only in the history.
- Cap tool output at the source (#9). Someone reported that one huge tool result can empty the summarizer's input and produce a blank summary (seen in the JS version; [forum](https://forum.langchain.com/t/deepagents-summarization-can-produce-an-empty-summary-when-a-single-tool-result-exceeds-trimtokenstosummarize/4751)).
- Tune the summarization trigger per role. The builder has long histories; the verifier has short ones.
- **Test (LangChain's own advice):** force summarization at a low threshold on eval runs and check that intent, scope and progress survive. Subtle drift caused by summarization is otherwise hard to attribute.
- **Don't add a second compressor on top.** Configure the built-in one.

### 9. Tool output shaping (Build): the biggest context lever
- The test runner returns `{passed, failed:[{id, symptom, evidence_path}], duration}`, not raw Playwright output.
- Build, typecheck and lint return the error list (file:line plus message, deduplicated, capped), with the full log saved to `/runs`.
- Logs return the tail plus extracted errors.
- File reads use line ranges by default.
- The browser sees a stripped DOM with roles, labels and test ids (Replit's approach).
- Large outputs always go to `/runs/...` with a path. The model reads more only on demand.

### 10. Prompt-cache layout (Configure)
- Put the stable prefix (system prompt, tool schemas) first and the dynamic injections (ledger, scope, status) last.
- Measure the cache-hit rate through OpenRouter in Phase 0 and track it in the CostMeter. A drop means something changed the prefix.

### 11. Subagent return contracts (Configure)
- Every subagent returns a **structured result** (`response_format`), never a transcript. Parents get only what they need, which is the point of isolating subagent context.
- Define the schemas for Verdict, ExplorerFindings, DecisionReport and IntentDraft.

### 12. Per-role tool sets (Configure)
- Give each subagent the smallest tool set its job needs. Fewer tools means better choices and a smaller prompt.
- The explorer has no file tools. The verifier has no code-write tools. The intent agent has no `execute`.

### 13. Project memory (Inherited + Configure)
- deepagents can load AGENTS.md-style memory files into the system prompt. Use one per project for **stack conventions and patterns that are known to work** (and, for imported repos, the inferred conventions).
- Keep it short and curated. It's context, not a log.

---

## Tools and concurrency

### 14. Parallel tool-call concurrency control (Build)
- **What you get by default:** `create_agent` dispatches multiple tool calls from one model turn **in parallel** using LangGraph's Send API ([reference](https://reference.langchain.com/python/langgraph.prebuilt/tool_node/)). Useful for reads; dangerous for writes.
- **Build a `wrap_tool_call` middleware with resource locks:**
  - read-only tools (read, grep, glob, ls, DB read queries) run fully in parallel;
  - writes and edits take a **per-path lock**, so two edits to the same file never race;
  - `execute` takes a **per-container lock by command class**: package install, migrations and builds are exclusive; harmless reads may run alongside;
  - the browser and Playwright runs use separate workers or contexts.
- Results come back in the original call order.
- **Subagent-level parallelism:** hidden variants and regression specs run as parallel Playwright workers. The explorer runs only after the gate. Never let two subagents write to `/app` at the same time.
- **Test:** a model turn that issues two edits to one file, plus an install alongside a build, must produce the same result as running them one after another.

### 15. Edit-tool robustness and post-edit hooks (Build)
- **Stale-read protection:** if a file changed since the agent last read it, reject the edit and ask for a re-read.
- **Ambiguous replacement:** a replace that matches more than once fails with the match locations.
- **Post-edit hook:** run the formatter on the changed file plus a fast typecheck of that file, and attach the results to the tool result. Fast feedback reduces build-loop iterations.

### 16. Tool schema quality (Configure, ongoing)
- Each tool needs a precise description, argument docs, an example, and actionable error messages.
- Tool descriptions are prompt. Version them and include them in ablations.

### 17. Sandbox resource limits (Build)
- CPU and memory limits per project container, disk quotas, and a max process count.
- A runaway `pnpm install` or fork bomb must not take down the host or other projects.

### 18. Background process supervision (Build)
- The harness, not the agent, owns long-lived processes: dev server, worker, `stripe-cli`, local S3, Mailpit.
- **Tools the agent gets:** `services.status()`, `services.restart(name)`, `services.logs(name, tail)`, `preview.url()`, which only answers after the boot gate passes.
- Health checks, automatic restart with backoff, and logs captured into `/runs` for verification and diagnosis.

---

## Reliability and observability

### 19. Operation journal for side effects (Build)
- Each side-effecting operation (provisioning, deploy, migration, DNS, preview teardown) is written to a journal with an **idempotency key** *before* it runs, then marked done or failed.
- After a crash or resume, reconcile against the journal: never run a deploy twice, and never leave a preview behind.

### 20. Tracing and observability (Build, Phase 1)
- **Record every model call** (role, model, tokens, cost, cache hits, latency) and **every tool call** (args, shaped result, duration, lock wait) as local JSONL per run. LangSmith export is optional.
- This feeds §9 of the brief, where trace mining turns failures into eval cases. LangChain credits trace analysis as central to their harness improvements.
- Record model versions and settings per run so evals can be reproduced.

### 21. Secret redaction (Build)
- Redact secret *values* from tool outputs, logs, traces and anything shown to models. Env var names stay visible; values never appear.
- Built-in PII middleware with custom detectors is one option. A simple redactor fed by the known-secrets list is another.

### 22. Structured-output validation and repair (Inherited + Configure)
- `response_format` for Verdict and the other contracts. On a parse or validation failure, retry once with the validation error attached, then fail loudly.
- **A malformed Verdict counts as gate failure, never as a pass.**

### 23. Per-model and per-role settings (Configure)
- Reasoning effort, temperature, max output, and prompt tweaks per role and model. deepagents' harness profiles are the mechanism to look at.
- Re-run the ablations whenever a model changes. Components exist to cover model weaknesses, and those weaknesses change.

### 24. Rate limits and provider failover (Inherited + Configure)
- OpenRouter routes between providers and fails over between them. Combine that with model retry and fallback middleware.
- Respect `Retry-After` and surface sustained rate limiting in the status line.

---

## Phase 0 additions (prove before building on them)
- Parallel tool calls really run in parallel in our setup, and the lock middleware serializes conflicting ones.
- Forced low-threshold summarization keeps ledger, scope and gate state intact.
- A tool result over 20k tokens is offloaded, with a preview the model can read back.
- Esc during a tool call: dangling calls get patched, resume works, git state stays consistent.
- Cache-hit rate through OpenRouter with our prefix layout.

## Sources
- Loop detection: [LangChain forum](https://forum.langchain.com/t/loop-prevention-in-deep-agents-with-repeated-tool-calls/4034), [OpenDev, arXiv 2603.05344](https://arxiv.org/pdf/2603.05344)
- Built-in middleware: [LangChain docs](https://docs.langchain.com/oss/python/langchain/middleware/built-in)
- Context compression: [deepagents context engineering](https://docs.langchain.com/oss/python/deepagents/context-engineering), [Context management for Deep Agents](https://blog.langchain.com/context-management-for-deepagents), [summarization edge case](https://forum.langchain.com/t/deepagents-summarization-can-produce-an-empty-summary-when-a-single-tool-result-exceeds-trimtokenstosummarize/4751)
- Parallel tool dispatch: [ToolNode / create_agent reference](https://reference.langchain.com/python/langgraph.prebuilt/tool_node/)
- Harness engineering and self-verification: [LangChain](https://blog.langchain.com/improving-deep-agents-with-harness-engineering)

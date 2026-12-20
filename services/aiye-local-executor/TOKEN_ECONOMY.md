# Token economy for orchestrators and relays (owner decision 2026-12-12)

Source: the "zero-waste token economy" rules of Dmitry Preobrazhensky's PAN (Private Agent Network), reviewed against this hub.
Tokens are one shared budget across every agent (Claude, Codex, Cursor, GigaChat, local models); waste in one session starves another.

**Scope.** These rules govern the *behaviour of systems and agents* (waiting, messaging, delegating, reading). They are NOT a coding style.
Code stays semantic: no regex substitutions standing in for understanding, no stripping words from text to "compress" it. If a rule below
needs text shortened, a model or a person shortens it by meaning, or the text is replaced by a reference.

## 1. Waiting and polling

The existing rule stays first: do not poll (CALLER_PROTOCOL 6b). Results arrive as receipts, Git or Drive; wait on the final status, not on ticks.
Where no event exists (an external CI run, a remote queue, a third-party approval), poll with backoff, never at a fixed high frequency:

| Situation | Interval |
|---|---|
| Something just happened | 60 s |
| Active wait for a known near event | 300 s |
| Idle watch | 1200 s or more |

After every consecutive "no change" check, lengthen the interval; reset it only when something changed.

## 2. Messages between agents (dispatch, relay, hub orders)

- Lead with the decision or action, not narrative. No pleasantries, no thanks.
- Acknowledgement is one line: `ACK re:<id> - actioned <what>`, at most 500 characters.
- A finding or report between agents is at most 2000 characters; the long form lives in a file, a Drive doc or a receipt and the message links it.
- Refer to earlier messages and jobs by id instead of repeating their content. If the receiver already has the context, do not re-explain it.
- Before relaying across agents, remove what the receiver already knows. This is done by meaning (rewrite or reference), never by pattern-stripping.
- These limits apply to agent-to-agent traffic. Replies to the owner are sized to the question: a simple question gets one line, a status check a short list.

## 3. Delegation

- Do not fork or spawn what can be done inline. Do not start a fresh agent when a fork with the shared cache works. Do not run parallel agents for sequential work.
- Hub orders keep their existing rules (role/model choice, one piece of work done by the orderer, duplicate gate); this section adds only: no order for something a single tool call answers.

## 4. Reading and tools

- Do not re-read what is already in context. Read ranges (offset/limit), not whole files, when ten lines are needed.
- Batch independent tool calls in one turn. Do not call a tool to confirm what the previous tool already said. Do not search for what context already gives.

## 5. What this does not change

- Context ceiling (~150k tokens, AGENTS.md "Правило оркестратора") and the Proteus-first rule are untouched.
- Safety, VPN, secrets and irreversible-action rules are untouched; economy never justifies skipping a check before such a step.
- Dmitry's session-name prefix convention is PAN-specific and is not adopted here.

## Open (not decided)

- Whether the hub should enforce the ACK/finding limits (reject or warn on `executor_*` messages) or only document them. Documentation only until the owner says otherwise.
- Whether the backoff table is applied inside hub code (`executor.py` waiters) or stays an instruction for callers. Needs a look at the existing waiters before any code change.

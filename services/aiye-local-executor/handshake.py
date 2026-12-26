"""The hub's standing recommendation to every caller (owner 2026-10-13): hand over GOALS, not crumbs.

Chats tend to cut work into tiny tasks and then supervise each crumb ("helicopter mum"). The agents behind the hub (Claude Code, Codex, Cursor,
OpenCode) are autonomous coders: they read a repository, plan, edit, run tests and fix. Small tasks waste their strengths, burn the caller's tool
calls, and multiply hand-offs where context is lost. One text, three places: the MCP server instructions (the handshake), the advice in a submit
reply, and CALLER_PROTOCOL.md section 0.
"""
from __future__ import annotations

HANDSHAKE = (
    "AIYE HUB - READ THIS FIRST. Give the agents GOALS, not tasks. "
    "For live AORUS interfaces the catalog provides executor_computer_use (Windows, HYDRA tabs, isolated visual sessions). "
    "State what must be TRUE at the end (the outcome), why it matters, what 'done' means (acceptance checks) and where to look (references); "
    "then trust the agent to plan and do the whole unit: one order may be an entire feature, a module, a refactor with its tests - not one function. "
    "Do not pre-chew the work into steps, do not dictate files and lines unless they are a constraint, do not poll or supervise each step. "
    "The hub already checks the result for you: it runs the project's tests itself, sends a failed test back to the author as a fix round "
    "(executor_order, fix_cycles, default 2), and a different agent reviews. So instead of tight control, give a clear goal, good references and "
    "acceptance criteria, and read the receipts afterwards. Use executor_plan when the goal is bigger than one agent's windows: a top planner splits it, you do not. "
    "If your prompt is over 6000 chars OR `max_seconds ≥ 3600` without an `order_id`, the hub will refuse (mode `refuse`) and ask for an `executor_plan`. "
    "Split only on real boundaries (independent modules, different repositories, a decision the owner must make). "
    "Audio to text: executor_transcribe / aiye-exec transcribe, never a coding agent."
)

MICRO_TASK = (
    "this looks like a crumb of a task ({chars} characters, no order, no goal). The agent behind the hub can take the whole unit of work: "
    "state the goal (what must be true at the end), the acceptance checks and the references, and send it as ONE executor_order (the hub runs tests, "
    "feeds failures back for fixing, and has it reviewed) instead of supervising step by step. Splitting into small tasks costs you tool calls and "
    "loses context between them; keep a task small only if it really is one small thing."
)

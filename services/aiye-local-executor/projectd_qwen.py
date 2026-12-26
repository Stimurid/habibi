"""Explicit Qwen transport for the installed Projectd graph. No fallback provider."""
import os
from pathlib import Path
import subprocess
import sys

MODELS = ("mai/qwen3.8-27b", "tyumgu/qwen3.8-27b-w4a16-awq")


class Backend:
    def __init__(self, model, op):
        if model not in MODELS:
            raise ValueError("QWEN_MODEL_REQUIRED")
        self.name = model
        self.op = op

    def stream(self, prompt, stop):
        from pantheon_runtimes.core.models import Finish
        import executor as hub
        if stop.is_set():
            raise RuntimeError("CANCELLED")
        agent = self.name.split("/")[0]
        root = Path(os.environ.get("AIYE_EXECUTOR_ROOT", "C:/AI/llm/aiye-executor"))
        if (agent in hub.block.agents(root) or hub.is_model_blocked(root, agent, self.name)
                or hub.budget.assess(hub.budget_key_of(agent, self.name)).state == hub.budget.EXHAUSTED):
            raise RuntimeError("QWEN_UNAVAILABLE")
        p = subprocess.run([sys.executable, str(Path(__file__).with_name("direct_run.py")),
                            "--agent", agent, "--model", self.name], input=prompt.encode(),
                           capture_output=True, timeout=600, env=dict(os.environ, AIYE_EXEC_JOB_ID=self.op))
        if p.returncode not in (0, 3) or not p.stdout.strip():
            raise RuntimeError("QWEN_CALL_FAILED")
        yield p.stdout.decode().strip()
        yield Finish("length" if p.returncode == 3 else "stop")


def ask(req, home, op):
    if req.get("user_confirmed") is not True or req.get("forms") or req.get("editorial_mode"):
        raise ValueError("QWEN_GRAPH_ONLY")
    sys.path.append("C:/projects/pantheon-runtimes")
    from pantheon_runtimes.core.gateway import Gateway
    from pantheon_runtimes.core.models import ModelChain
    from pantheon_runtimes.runtimes.projectd.runtime import ProjectdRuntime
    from pantheon_runtimes.runtimes.projectd.canon import Canon
    backend = Backend(req["models"][0], op)
    class QwenRuntime(ProjectdRuntime):
        def budget(self, history=(), material="", question=""):
            # Reserve 4096 output and 12000 state tokens for this transport.
            left = int((131072 - 4096 - 12000) * 1.5) - self._fixed_chars(history, material, question)
            if left <= 0:
                raise ValueError("QWEN_CONTEXT_TOO_SMALL")
            return left
    runtime = QwenRuntime(Canon(), ModelChain([backend]), window_tokens=131072, max_attempts=1)
    result = Gateway(home / "qwen-sessions", {"projectd": runtime}).ask(req["envelope"], req["question"], [])
    result["receipt"]["hub_model"] = backend.name
    result["ok"] = bool(result.get("text"))
    return result

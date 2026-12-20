"""B18 (until-green) loop adapter: wires loop_engine.Runner to pipeline.spawn_fix.

Compatibility adapter for pipeline.spawn_fix. It mirrors the legacy guards,
order mutation, and review dependency chain without new stop decisions.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import pipeline
import loop_engine


class B18Runner(loop_engine.Runner):
    def __init__(self, root: Path, submit_fn=None, json_read_fn=None, json_write_fn=None):
        super().__init__(root)
        self._submit = submit_fn or self._default_submit
        self._json_read = json_read_fn or self._default_json_read
        self._json_write = json_write_fn or self._default_json_write
        self.last_fix_id: str | None = None

    def run(self, loop_def: loop_engine.LoopDef, ctx: dict[str, Any]) -> loop_engine.LoopSignal:
        """Compatibility adapter: no new stop rule changes B18's decisions."""
        spec = ctx.get("spec")
        if not isinstance(spec, dict):
            return loop_engine.LoopSignal.LOOP_CONTINUE
        self.last_fix_id = pipeline.spawn_fix(self.root, spec, ctx["job_id"], ctx.get("tests_result"),
                                               self._submit, self._json_read, self._json_write)
        return loop_engine.LoopSignal.LOOP_CONTINUE

    def _default_submit(self, r: Path, raw: dict[str, Any]) -> str:
        import executor
        return executor.submit(r, raw, internal=True)

    def _default_json_read(self, path: Path) -> Any:
        import json
        return json.loads(path.read_text(encoding="utf-8"))

    def _default_json_write(self, path: Path, obj: Any) -> None:
        import json
        path.write_text(json.dumps(obj, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")

    def _trigger_and_submit(
        self, loop_def: loop_engine.LoopDef, branch: loop_engine.LoopBranch,
        ctx: dict[str, Any], state: loop_engine.LoopState
    ) -> str | None:
        order_id = ctx.get("instance_key") or ctx.get("order_id")
        failed_job_id = ctx.get("job_id")
        tests_result = ctx.get("tests_result")

        if not order_id or not failed_job_id or not tests_result:
            return None

        spec = ctx.get("spec")
        if not isinstance(spec, dict):
            return None

        fix_id = pipeline.spawn_fix(
            self.root, spec, failed_job_id, tests_result,
            self._submit,
            self._json_read,
            self._json_write
        )
        self.last_fix_id = fix_id
        return fix_id

    def _check(
        self, branch: loop_engine.LoopBranch, step_job_id: str | None,
        ctx: dict[str, Any], state: loop_engine.LoopState
    ) -> dict[str, Any]:
        if not step_job_id:
            return {"ok": False, "verdict": None}

        folder = self.root / "jobs" / step_job_id
        receipt = self._json_read(folder / "receipt.json") if (folder / "receipt.json").exists() else {}
        tests = receipt.get("tests") or {}
        verdict = tests.get("verdict")

        return {"ok": verdict == "PASS", "verdict": verdict}

    def _feed(
        self, branch: loop_engine.LoopBranch, check_result: dict[str, Any] | None,
        ctx: dict[str, Any], state: loop_engine.LoopState
    ) -> None:
        pass

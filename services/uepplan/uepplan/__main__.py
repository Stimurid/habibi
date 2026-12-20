from __future__ import annotations

import argparse
import json
from pathlib import Path

from .adapter import run_adapter
from .ledger import append_event, verify_chain
from .planner import plan


def load(path: str) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def main() -> None:
    parser = argparse.ArgumentParser(prog="uepplan")
    sub = parser.add_subparsers(dest="command", required=True)
    p_plan = sub.add_parser("plan")
    p_plan.add_argument("scenario")
    p_plan.add_argument("--ledger")
    p_plan.add_argument("--out")
    p_adapter = sub.add_parser("adapter")
    p_adapter.add_argument("scenario")
    p_adapter.add_argument("--config", required=True)
    p_adapter.add_argument("--execute-safe", action="store_true")
    p_adapter.add_argument("--out")
    p_verify = sub.add_parser("verify-ledger")
    p_verify.add_argument("ledger")
    args = parser.parse_args()
    if args.command == "plan":
        result = plan(load(args.scenario))
        if args.ledger:
            append_event(Path(args.ledger), "DECISION_RECORDED", result)
        text = json.dumps(result, ensure_ascii=False, indent=2)
        if args.out:
            Path(args.out).write_text(text + "\n", encoding="utf-8")
        print(text)
    elif args.command == "adapter":
        result = run_adapter(load(args.scenario), load(args.config), execute_safe=args.execute_safe)
        text = json.dumps(result, ensure_ascii=False, indent=2)
        if args.out:
            Path(args.out).parent.mkdir(parents=True, exist_ok=True)
            Path(args.out).write_text(text + "\n", encoding="utf-8")
        print(text)
    else:
        ok = verify_chain(Path(args.ledger))
        print(json.dumps({"ledger": args.ledger, "valid_hash_chain": ok}))
        raise SystemExit(0 if ok else 1)


if __name__ == "__main__":
    main()


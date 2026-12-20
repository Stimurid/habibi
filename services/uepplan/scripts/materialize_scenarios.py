from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from uepplan.scenarios import names, scenario

target = Path("scenarios")
target.mkdir(exist_ok=True)
for name in names():
    (target / f"{name}.json").write_text(
        json.dumps(scenario(name), ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
print(f"materialized {len(names())} scenarios in {target}")


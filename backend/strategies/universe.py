"""Which coins a plug-in strategy may buy at a given time (universe.json, or STRATEGY_UNIVERSE_FILE)."""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from ..config import CRYPTO

BIAS = "Survivorship bias: the coins are today's largest, so past results look better than they would have been."


class Universe:
    def __init__(self, data: dict) -> None:
        self.point_in_time = bool(data.get("point_in_time", False))
        self.snapshots = sorted((datetime.fromisoformat(s["from"]).replace(tzinfo=timezone.utc).timestamp(), tuple(s["coins"])) for s in data["snapshots"])
        unknown = sorted({c for _, coins in self.snapshots for c in coins} - set(CRYPTO))
        if not self.snapshots or unknown:
            raise ValueError(f"Coin list: unknown coins {', '.join(unknown)}." if unknown else "Coin list: no snapshots.")

    @classmethod
    def load(cls, path: Optional[str] = None) -> "Universe":
        file = path or os.getenv("STRATEGY_UNIVERSE_FILE", "").strip() or Path(__file__).with_name("universe.json")
        return cls(json.loads(Path(file).read_text(encoding="utf-8")))

    def allows(self, coin: str, ts: float) -> bool:
        """Membership at ``ts``, from the newest snapshot that already existed then."""
        now = [coins for at, coins in self.snapshots if at <= ts]
        return bool(now) and coin in now[-1]

"""Per-chat message debounce, ported from MaiBot (src/chat/debounce/controller.py, GPL-3.0).

A batch opens "quiet" (nobody spoke for 30 s) or "active"; follow-ups from the same
person and from someone else extend it by different amounts; a bare picture waits at
least 4 s for its caption; a pure sticker can end a batch early but never extends it;
a whole batch and an @ have hard caps.  Pure bookkeeping: the loop reads ``deadline``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

DebounceMode = Literal["fast", "natural", "steady"]


@dataclass(frozen=True)
class WaitTimes:
    quiet: float
    active: float
    same_author: float
    different_author: float
    batch_limit: float = 8.0
    mention_limit: float = 1.0


WAIT_PROFILES: dict[str, WaitTimes] = {
    "fast": WaitTimes(1.0, 3.0, 1.0, 0.5),
    "natural": WaitTimes(2.0, 5.0, 2.0, 0.5),
    "steady": WaitTimes(4.0, 7.0, 4.0, 2.0),
}
GROUP_WAIT_PROFILES: dict[str, WaitTimes] = {
    "fast": WAIT_PROFILES["fast"],
    "natural": WaitTimes(2.5, 6.0, 2.5, 1.0, batch_limit=10.0, mention_limit=2.0),
    "steady": WaitTimes(5.0, 9.0, 5.0, 3.0, batch_limit=12.0, mention_limit=3.5),
}
QUIET_THRESHOLD = 30.0
BARE_IMAGE_MIN_WAIT = 4.0


class Debouncer:
    """One per chat. Times are on one clock (time.time())."""

    def __init__(self) -> None:
        self.first: float | None = None
        self.batch_deadline: float | None = None
        self.last_arrival: float | None = None
        self.last_author: str | None = None
        self.deadline: float | None = None
        self.urgent: float | None = None

    def observe(self, *, author: str, arrival: float, now: float, is_bare_image: bool = False,
                is_pure_emoji: bool = False, at_me: bool = False, mode: str = "natural",
                is_group: bool = False) -> str:
        waits = (GROUP_WAIT_PROFILES if is_group else WAIT_PROFILES).get(mode, WAIT_PROFILES["natural"])
        previous_arrival, previous_author = self.last_arrival, self.last_author
        if self.last_arrival is not None:
            arrival = max(arrival, self.last_arrival)
        self.last_arrival, self.last_author = arrival, author
        new_batch = self.first is None
        if new_batch:
            self.first = arrival
        assert self.first is not None
        limit_all = self.first + waits.batch_limit
        self.batch_deadline = limit_all if self.batch_deadline is None else min(self.batch_deadline, limit_all)
        if at_me:
            urgent = arrival + waits.mention_limit
            self.urgent = urgent if self.urgent is None else min(self.urgent, urgent)
        # A batch already due (the loop was busy) is not extended by more messages.
        if self.deadline is not None and self.deadline <= now:
            return "批次已到期，不再延长等待"
        reasons = []
        limit = self.batch_deadline if self.urgent is None else min(self.batch_deadline, self.urgent)
        if new_batch:
            active = previous_arrival is not None and arrival - previous_arrival <= QUIET_THRESHOLD
            wait = waits.active if active else waits.quiet
            reasons.append(f"{'活跃' if active else '安静'}开批 {wait:g} 秒")
            if is_bare_image:
                reasons.append("裸图开批至少 4 秒")
                wait = max(wait, BARE_IMAGE_MIN_WAIT)
        else:
            same = author == previous_author
            wait = waits.same_author if same else waits.different_author
            reasons.append(f"{'同人续发' if same else '换人'} {wait:g} 秒")
        candidate = arrival + wait
        if is_pure_emoji and not new_batch and self.deadline is not None:
            reasons.append("纯表情包不延长等待")
            candidate = min(candidate, self.deadline)
        if candidate > self.batch_deadline:
            reasons.append(f"受整批 {self.batch_deadline - self.first:g} 秒上限限制")
        if self.urgent is not None and candidate > self.urgent:
            reasons.append("受@或提及上限限制")
        self.deadline = min(candidate, limit)
        return "；".join(reasons)

    def due(self, now: float) -> bool:
        return self.deadline is not None and self.deadline <= now

    def finish(self, now: float) -> None:
        if self.deadline is not None:
            self.deadline = min(self.deadline, now)

    def consume(self) -> None:
        """Close the batch; remember the last arrival and author for the next one."""
        self.first = self.batch_deadline = self.deadline = self.urgent = None

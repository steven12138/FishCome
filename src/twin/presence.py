"""When is the owner usually around? Learned from when they actually send messages.

A person does not see a message the instant it arrives: at 4am they are asleep,
during a busy stretch they glance at the phone every so often. `Presence` keeps
a smoothed hour-of-day histogram of the owner's own messages (local time) and
answers two questions for the attention loop:

* `level(t)`  – 0..1, how typical it is for the owner to be messaging at `t`;
* `defer(t)`  – seconds until the owner would plausibly look at the phone again
  (0 when they are usually active at this hour).
"""

from __future__ import annotations

import random
import time
from dataclasses import dataclass, field

from .events import Message

AWAKE = 0.2           # hours below this share of the busiest hour count as "away"
MIN_SAMPLES = 40      # fewer owner messages than this: assume always around


@dataclass
class Presence:
    hours: list[float] = field(default_factory=lambda: [1.0] * 24)
    samples: int = 0

    @classmethod
    def learn(cls, history: list[Message]) -> "Presence":
        counts = [0.0] * 24
        n = 0
        for m in history:
            if m.outgoing and not m.by_agent and m.ts:
                counts[time.localtime(m.ts).tm_hour] += 1
                n += 1
        if n < MIN_SAMPLES:
            return cls(samples=n)
        smooth = [0.25 * counts[(h - 1) % 24] + 0.5 * counts[h] + 0.25 * counts[(h + 1) % 24]
                  for h in range(24)]
        peak = max(smooth) or 1.0
        return cls([v / peak for v in smooth], n)

    def level(self, t: float | None = None) -> float:
        lt = time.localtime(time.time() if t is None else t)
        h, frac = lt.tm_hour, lt.tm_min / 60
        return (1 - frac) * self.hours[h] + frac * self.hours[(h + 1) % 24]

    def defer(self, t: float | None = None, max_hours: float = 9.0) -> float:
        """Seconds until the owner would look again; 0 if this is an active hour."""
        now = time.time() if t is None else t
        if self.level(now) >= AWAKE:
            return 0.0
        step = 600.0
        waited = 0.0
        while waited < max_hours * 3600:
            waited += step
            if self.level(now + waited) >= AWAKE:
                # Wake-up is not punctual: land somewhere in the next half hour.
                return min(max_hours * 3600, waited + random.uniform(0, 1800))
        return max_hours * 3600

    def glance(self, t: float | None = None) -> float:
        """While around, how long until the next look at the phone (seconds).

        Busier hours mean shorter gaps; a long-tailed draw keeps it irregular.
        """
        level = max(AWAKE, self.level(t))
        mean = 4.0 + 40.0 * (1 - level)          # ~4s at peak hours, ~36s at quiet ones
        return min(180.0, random.expovariate(1 / mean))

    def describe(self) -> dict:
        active = [h for h in range(24) if self.hours[h] >= AWAKE]
        return {"samples": self.samples, "active_hours": active,
                "levels": [round(v, 2) for v in self.hours]}


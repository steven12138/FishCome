"""When to speak: debounce windows, reply latency and gaps between bubbles.

Latency and typing speed come from the owner's own history with this person
(see `memory.style`), split by whether a conversation is already running:
people answer within seconds mid-conversation and much later when a message
arrives cold. Config values are fallbacks and caps.
"""

import random
from statistics import median

from .memory.style import Style


class Rhythm:
    def __init__(self, options: dict):
        self.options = options

    def seconds(self, key: str, default: float) -> float:
        return max(0.0, float(self.options.get(key, default)))

    def quiet(self, active: bool, mentioned: bool) -> float:
        if mentioned:
            return self.seconds("mentioned", 1)
        return self.seconds("active", 4.5) if active else self.seconds("quiet", 2.5)

    def latency(self, style: Style, active: bool = False) -> float:
        samples = style.active_latencies if active and len(style.active_latencies) >= 3 else style.latencies
        if len(samples) >= 3:
            # Resample an observed latency with a little jitter so replies are not
            # copies of one value.
            delay = random.choice(samples) * random.uniform(0.8, 1.2)
        else:
            delay = self.seconds("latency", 1.5)
        return min(self.seconds("max_latency", 60), delay)

    def gap(self, text: str, style: Style) -> float:
        speed = median(style.speeds) if len(style.speeds) >= 3 else self.seconds("chars_per_second", 5)
        return min(self.seconds("max_gap", 5), max(0.25, len(text) / max(1, speed)))

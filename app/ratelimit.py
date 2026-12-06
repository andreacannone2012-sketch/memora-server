"""Rate limiting degli errori di autenticazione, per IP (finestra scorrevole)."""

from __future__ import annotations

import math
import time
from collections import deque
from typing import Callable


class AuthLimiter:
    def __init__(
        self,
        limit: int,
        window_s: float,
        *,
        max_entries: int = 10_000,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.limit = limit
        self.window_s = window_s
        self.max_entries = max_entries
        self._clock = clock
        self._failures: dict[str, deque[float]] = {}

    def _prune(self, ip: str, now: float) -> deque[float] | None:
        dq = self._failures.get(ip)
        if dq is None:
            return None
        cutoff = now - self.window_s
        while dq and dq[0] <= cutoff:
            dq.popleft()
        if not dq:
            del self._failures[ip]
            return None
        return dq

    def blocked(self, ip: str) -> bool:
        dq = self._prune(ip, self._clock())
        return dq is not None and len(dq) >= self.limit

    def retry_after(self, ip: str) -> int:
        now = self._clock()
        dq = self._prune(ip, now)
        if not dq:
            return 1
        return max(1, math.ceil(dq[0] + self.window_s - now))

    def record_failure(self, ip: str) -> None:
        now = self._clock()
        if ip not in self._failures and len(self._failures) >= self.max_entries:
            # evita crescita illimitata: butta via le voci scadute, poi la più vecchia
            for key in list(self._failures):
                self._prune(key, now)
            if len(self._failures) >= self.max_entries:
                oldest = min(self._failures, key=lambda k: self._failures[k][-1])
                del self._failures[oldest]
        self._failures.setdefault(ip, deque()).append(now)

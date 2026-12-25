"""Budget, step tracking, and stagnation detection for CAD digitization agent."""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from typing import Any


@dataclass
class CadAgentBudget:
    """Tracks steps, elapsed wall time, tokens, and repetitive stagnation loops.

    ``budget_s == 0`` disables the wall-time cap (unlimited time; bounded only by
    ``max_steps`` and operator cancellation).
    """

    max_steps: int = 200
    budget_s: float = 7200.0
    stagnation_repeat_limit: int = 3
    steps_used: int = 0
    elapsed_prior_s: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    started_monotonic: float = field(default_factory=time.monotonic)
    recent_signatures: list[str] = field(default_factory=list)
    soft_ceiling_warned: bool = False

    def elapsed_s(self, now: float | None = None) -> float:
        cur = time.monotonic() if now is None else now
        return max(0.0, self.elapsed_prior_s + (cur - self.started_monotonic))

    def record_usage(self, input_tokens: int | None, output_tokens: int | None) -> None:
        if isinstance(input_tokens, int) and input_tokens > 0:
            self.input_tokens += input_tokens
        if isinstance(output_tokens, int) and output_tokens > 0:
            self.output_tokens += output_tokens

    def record_step(
        self,
        *,
        tool_name: str,
        arguments: dict[str, Any],
        ok: bool,
        error_head: str = "",
    ) -> str | None:
        """Advance step counter and return a soft warning if stagnation or high usage occurs."""
        self.steps_used += 1
        sig_payload = json.dumps(
            {
                "tool": tool_name,
                "args": arguments,
                "ok": bool(ok),
                "err": (error_head or "")[:120],
            },
            sort_keys=True,
            ensure_ascii=False,
            default=str,
        )
        sig = hashlib.sha1(sig_payload.encode("utf-8")).hexdigest()[:12]
        self.recent_signatures.append(sig)
        if len(self.recent_signatures) > 12:
            self.recent_signatures = self.recent_signatures[-12:]

        warnings: list[str] = []
        n = self.stagnation_repeat_limit
        if len(self.recent_signatures) >= n and len(set(self.recent_signatures[-n:])) == 1:
            warnings.append(
                f"Обнаружено зацикливание: одинаковый вызов/ошибка `{tool_name}` "
                f"повторился {n} раза подряд. Измени подход, прочитай методику или "
                "переходи к finalize/refuse."
            )

        if not self.soft_ceiling_warned:
            step_near = self.max_steps > 0 and self.steps_used >= max(1, int(self.max_steps * 0.85))
            time_near = self.budget_s > 0 and self.elapsed_s() >= self.budget_s * 0.85
            if step_near or time_near:
                self.soft_ceiling_warned = True
                warnings.append(
                    "Осталось мало шагов/бюджета прогона — переходи к finalize с лучшей сборкой."
                )

        return "\n".join(warnings) if warnings else None

    def is_exhausted(self, now: float | None = None) -> tuple[bool, str]:
        if self.max_steps > 0 and self.steps_used >= self.max_steps:
            return True, "max_steps_exceeded"
        if self.budget_s > 0 and self.elapsed_s(now=now) >= self.budget_s:
            return True, "time_budget_exceeded"
        return False, ""

    def status_footer(self) -> str:
        elapsed = self.elapsed_s()
        if self.budget_s > 0:
            return f"[Шаг {self.steps_used}/{self.max_steps} · {elapsed:.0f}/{self.budget_s:.0f}с]"
        return f"[Шаг {self.steps_used}/{self.max_steps} · {elapsed:.0f}с]"

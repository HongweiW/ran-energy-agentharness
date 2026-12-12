"""
Fail closed: what the harness does when an LLM gives no usable answer.

Until 2026-12-11 the loop failed open. An unreadable Validator reply was read
as "no rejections", so every proposed sleep went through, and a Planner that
did not answer was silently replaced by the harness's candidate list. Now a
failed LLM is a fault (AGENTIC_PRODUCT_ROADMAP.md item 1):

  Planner unreadable / cut_off / timeout / error
      → no new sleeps this step; the wakes the harness itself asks for
        (surge, QoS, must be on air, rollback) still go
  Validator unreadable / cut_off / timeout / error
      → every sleep rejected ("validator_unavailable: <status>"), wakes
        approved (they only add capacity)
  N failed steps in a row               → degraded mode for M steps: no LLM
                                          calls, no new sleeps, harness wakes only;
                                          then the LLMs are tried again, and one
                                          more failure re-opens the breaker

A deliberate empty Planner answer ("[]") is an answer, not a failure: the
harness still acts on its candidate list as before, logged as planner_status
"empty" with the "[fallback]" marker.

fallback="permissive" keeps the old behaviour exactly (no fail-closed, no
breaker), so runs made before this change reproduce; experiments use it with
--legacy or --fallback permissive.

Role in the harness: AgentHarness (agent/harness.py) holds one
CircuitBreaker per run and logs planner_status, validator_status,
degraded_mode and safety_events per step (iterations.jsonl).
"""
from __future__ import annotations

from dataclasses import dataclass, field

from agent.llm_call import FAILED


@dataclass(frozen=True)
class SafetyConfig:
    """How the harness treats LLM failures (module doc)."""
    fallback: str = "safe"            # safe | permissive (the pre-2026-12-11 behaviour)
    breaker_failures: int = 3         # failed steps in a row that open the breaker
    breaker_hold_steps: int = 4       # steps in degraded mode before the LLMs are tried again

    def __post_init__(self) -> None:
        """Refuse an unknown fallback or breaker settings out of range when the config is made."""
        if self.fallback not in ("safe", "permissive"):
            raise ValueError(f"fallback must be 'safe' or 'permissive', not {self.fallback!r}")
        if self.breaker_failures < 1 or self.breaker_hold_steps < 0:
            raise ValueError("breaker_failures must be ≥ 1 and breaker_hold_steps ≥ 0")

    @property
    def fail_closed(self) -> bool:
        """True with the safe fallback: a failed LLM reply means no new sleeps or cuts."""
        return self.fallback == "safe"


PERMISSIVE = SafetyConfig(fallback="permissive")


@dataclass
class CircuitBreaker:
    """Counts failed steps and holds the loop in degraded mode after too many."""
    cfg: SafetyConfig
    failures: int = 0                 # failed steps in a row
    open_until: int = -1              # last step of the current degraded period
    events: list[str] = field(default_factory=list)

    def degraded(self, step: int) -> bool:
        """True while the breaker is open: skip the LLMs this step."""
        return self.cfg.fail_closed and step <= self.open_until

    def record(self, step: int, statuses: list[str]) -> list[str]:
        """Count this step's LLM statuses; returns the step's events (breaker opened/closed)."""
        events: list[str] = []
        if not self.cfg.fail_closed:
            return events
        if step <= self.open_until:            # degraded step: no LLM was asked
            if step == self.open_until:
                events.append(f"breaker half-open: LLMs tried again from step {step + 1}")
                self.failures = self.cfg.breaker_failures - 1   # one more failure re-opens it
        elif any(s in FAILED for s in statuses):
            self.failures += 1
            if self.failures >= self.cfg.breaker_failures:
                self.open_until = step + self.cfg.breaker_hold_steps
                events.append(f"breaker open: {self.failures} failed LLM step(s) in a row; "
                              f"degraded mode (no LLM, no new sleeps) until step {self.open_until}")
                self.failures = 0
        else:
            self.failures = 0
        self.events += events
        return events

"""
One way to call an LLM: a time budget, retries, and a status the harness can act on.

Before this module every caller ran llm.invoke() bare. A failed or hung call
raised out of the loop, and a reply that could not be read looked the same as
a deliberate empty answer. Now:

  call(llm, messages)  -> LLMReply(content, status, error, elapsed_s, attempts)
      status  "ok"       the model answered (whatever it said)
              "timeout"  no answer within the time budget (LLM_CALL_TIMEOUT, default 600 s)
              "error"    the call raised, after LLM_CALL_RETRIES retries (default 1)

The Planner and Validator keep their old return shapes (the explainer and the
evals wrap them), so a failed call is passed on as a marked raw reply:
"[llm-timeout] ..." or "[llm-error] ...". status_of() turns a raw reply back
into one status, using the caller's reader to tell an answer from prose:

  ok          a readable answer
  empty       a readable answer with nothing in it (Planner: [])
  unreadable  the model answered, but no answer of the expected shape was found
  timeout / error   the call itself failed

Role in the harness: agent/planner.py and agent/validator.py call call();
agent/harness.py reads status_of() for both replies and fails closed on any
status in FAILED (agent/safety.py).
"""
from __future__ import annotations

import os
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass
from typing import Any, Callable

TIMEOUT_MARK = "[llm-timeout]"
ERROR_MARK = "[llm-error]"
FAILED = frozenset({"unreadable", "timeout", "error"})


@dataclass
class LLMReply:
    """The outcome of one call: the reply text, or why there is none."""
    content: str
    status: str          # ok | timeout | error
    error: str = ""
    elapsed_s: float = 0.0
    attempts: int = 1

    @property
    def raw(self) -> str:
        """The text to log and parse: the content, or a marked failure."""
        if self.status == "timeout":
            return f"{TIMEOUT_MARK} no reply within the time budget ({self.error})"
        if self.status == "error":
            return f"{ERROR_MARK} {self.error}"
        return self.content


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except ValueError:
        return default


def call(llm, messages: list[dict], *, timeout_s: float | None = None,
         retries: int | None = None, backoff_s: float = 1.0) -> LLMReply:
    """Invoke llm on messages within timeout_s, retrying errors (not timeouts).

    A timed-out call is abandoned, not cancelled: its thread finishes in the
    background and its answer is dropped. The client's own request_timeout
    (experiments/common.get_llm) normally ends it first; this is the backstop.
    """
    timeout_s = timeout_s if timeout_s is not None else _env_float("LLM_CALL_TIMEOUT", 600.0)
    retries = retries if retries is not None else int(_env_float("LLM_CALL_RETRIES", 1))
    t0 = time.time()
    error = ""
    for attempt in range(1, retries + 2):
        pool = ThreadPoolExecutor(max_workers=1)
        try:
            future = pool.submit(llm.invoke, messages)
            response = future.result(timeout=timeout_s)
            return LLMReply(content=getattr(response, "content", "") or "", status="ok",
                            elapsed_s=time.time() - t0, attempts=attempt)
        except FutureTimeout:
            return LLMReply(content="", status="timeout", error=f"{timeout_s:g} s",
                            elapsed_s=time.time() - t0, attempts=attempt)
        except Exception as exc:   # any client error: retried, then reported
            error = f"{type(exc).__name__}: {exc}"[:300]
            if attempt <= retries:
                time.sleep(backoff_s * attempt)
        finally:
            pool.shutdown(wait=False)
    return LLMReply(content="", status="error", error=error, elapsed_s=time.time() - t0,
                    attempts=retries + 1)


def status_of(raw: str | None, reader: Callable[[str], Any]) -> str:
    """The status of a raw Planner or Validator reply (see the module doc).

    reader returns the parsed answer or None when the reply has none; an
    answer that is an empty list counts as "empty"."""
    raw = raw or ""
    if raw.startswith(TIMEOUT_MARK):
        return "timeout"
    if raw.startswith(ERROR_MARK):
        return "error"
    answer = reader(raw)
    if answer is None:
        return "unreadable"
    return "empty" if answer == [] else "ok"

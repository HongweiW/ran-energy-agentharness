"""
One way to call an LLM: a time budget, retries, and a status the harness can act on.

Before this module every caller ran llm.invoke() bare. A failed or hung call
raised out of the loop, and a reply that could not be read looked the same as
a deliberate empty answer. Now:

  call(llm, messages)  -> LLMReply(content, status, error, elapsed_s, attempts)
      status  "ok"       the model answered (whatever it said)
              "timeout"  no answer within the time budget (LLM_CALL_TIMEOUT, default 600 s)
              "error"    the call raised, after LLM_CALL_RETRIES retries (default 1)

call(llm, messages, reply="planner.actions") also asks the endpoint to enforce
that reply's JSON Schema (agent/replies.py): response_format json_schema, which
vLLM turns into guided decoding. LLMReply.format then says "json_schema"; it is
"text" when no reply was named, the client cannot bind one (the code stand-ins),
LLM_STRUCTURED=off, or the endpoint refused the schema. A refusal (HTTP 400/422)
repeats the call as plain text at once, so a run never fails for asking; when
the plain call works, the endpoint is not asked for a schema again.

A reply that hit the token limit (finish_reason "length"; with a schema the
OpenAI client raises instead) is passed on with its text, marked
"[llm-cutoff]": a reasoning model can spend the whole budget thinking and
never reach its answer. status_of() calls it "cut_off" when no answer can be
read from it. Like "unreadable" it is a failure, but the fix differs: a
larger LLM_MAX_TOKENS, not a schema.

The Planner and Validator keep their old return shapes (the explainer and the
evals wrap them), so a failed call is passed on as a marked raw reply:
"[llm-timeout] ..." or "[llm-error] ...". status_of() turns a raw reply back
into one status, using the caller's reader to tell an answer from prose:

  ok          a readable answer
  empty       a readable answer with nothing in it (Planner: [])
  unreadable  the model answered, but no answer of the expected shape was found
  cut_off     the reply hit the token limit before an answer of that shape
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
CUTOFF_MARK = "[llm-cutoff]"
STRUCTURED_ENV = "LLM_STRUCTURED"        # auto (default): enforce the reply schema where the endpoint can; off
ERROR_MARK = "[llm-error]"
FAILED = frozenset({"unreadable", "cut_off", "timeout", "error"})


@dataclass
class LLMReply:
    """The outcome of one call: the reply text, or why there is none."""
    content: str
    status: str          # ok | timeout | error
    error: str = ""
    elapsed_s: float = 0.0
    attempts: int = 1
    format: str = "text"   # json_schema: the endpoint enforced the reply's schema; text: it did not
    cut_off: bool = False  # the reply hit the token limit (finish_reason "length")
    tokens_in: int | None = None    # prompt and completion tokens, when the endpoint reports them
    tokens_out: int | None = None

    @property
    def raw(self) -> str:
        """The text to log and parse: the content, or a marked failure."""
        if self.status == "timeout":
            return f"{TIMEOUT_MARK} no reply within the time budget ({self.error})"
        if self.status == "error":
            return f"{ERROR_MARK} {self.error}"
        if self.cut_off:
            return f"{CUTOFF_MARK} the reply hit the token limit (LLM_MAX_TOKENS)\n{self.content}"
        return self.content


def _env_float(name: str, default: float) -> float:
    """A float from the environment (LLM_TIMEOUT and the like); the default when unset or unreadable."""
    try:
        return float(os.getenv(name, default))
    except ValueError:
        return default


# Endpoints (base URL | model) that refused a response_format in this process
_REFUSED: set[str] = set()


def structured_mode() -> str:
    """LLM_STRUCTURED: "auto" (default) or "off"."""
    return "off" if os.getenv(STRUCTURED_ENV, "auto").strip().lower() in ("off", "0", "false", "no") else "auto"


def _endpoint(llm) -> str:
    """The key under which an endpoint that refused response_format is remembered: base URL and model."""
    return f"{getattr(llm, 'openai_api_base', '') or ''}|{getattr(llm, 'model_name', '') or ''}"


def _runner(llm, reply: str | None):
    """(what to invoke, format): the client bound to the reply's schema when it can be."""
    # bind is looked up on the class: a client defines it there (a test's Mock answers to any name)
    if (reply is None or structured_mode() == "off" or not callable(getattr(type(llm), "bind", None))
            or _endpoint(llm) in _REFUSED):
        return llm, "text"
    from agent.replies import REPLIES
    return llm.bind(response_format=REPLIES[reply].response_format), "json_schema"


def _refused(exc: Exception) -> bool:
    """The endpoint turned the request down (as it does for an unknown response_format)."""
    return getattr(exc, "status_code", None) in (400, 422) or type(exc).__name__ in (
        "BadRequestError", "UnprocessableEntityError", "NotImplementedError")


def _cut_off(exc: Exception) -> str | None:
    """The text of a reply that hit the token limit (the OpenAI client raises on those when a schema
    was asked for), or None for any other error."""
    if type(exc).__name__ != "LengthFinishReasonError":
        return None
    try:
        return exc.completion.choices[0].message.content or ""
    except (AttributeError, IndexError):
        return ""


def call(llm, messages: list[dict], *, reply: str | None = None, timeout_s: float | None = None,
         retries: int | None = None, backoff_s: float = 1.0) -> LLMReply:
    """_call in a span of the step's trace (agent/trace.py): llm.<reply id>, with the model, the
    status, the format and the attempts."""
    from agent.trace import span
    with span(f"llm.{reply or 'text'}", model=str(getattr(llm, "model_name", "") or type(llm).__name__)) as sp:
        out = _call(llm, messages, reply=reply, timeout_s=timeout_s, retries=retries, backoff_s=backoff_s)
        sp.update(status=out.status, format=out.format, attempts=out.attempts,
                  **({"tokens_in": out.tokens_in} if out.tokens_in is not None else {}),
                  **({"tokens_out": out.tokens_out} if out.tokens_out is not None else {}))
        return out


def _call(llm, messages: list[dict], *, reply: str | None = None, timeout_s: float | None = None,
          retries: int | None = None, backoff_s: float = 1.0) -> LLMReply:
    """Invoke llm on messages within timeout_s, retrying errors (not timeouts).

    reply: the id of the expected reply (agent/replies.py), whose schema the
    endpoint is asked to enforce. A timed-out call is abandoned, not
    cancelled: its thread finishes in the background and its answer is
    dropped. The client's own request_timeout (experiments/common.get_llm)
    normally ends it first; this is the backstop.
    """
    timeout_s = timeout_s if timeout_s is not None else _env_float("LLM_CALL_TIMEOUT", 600.0)
    retries = retries if retries is not None else int(_env_float("LLM_CALL_RETRIES", 1))
    runner, fmt = _runner(llm, reply)
    t0 = time.time()
    error = ""
    attempt = 0
    refused = False    # the endpoint turned the schema down; remembered if plain text then works
    while attempt <= retries:
        attempt += 1
        pool = ThreadPoolExecutor(max_workers=1)
        try:
            future = pool.submit(runner.invoke, messages)
            response = future.result(timeout=timeout_s)
            if refused:
                _REFUSED.add(_endpoint(llm))
            meta = getattr(response, "response_metadata", None)
            t_in, t_out = _tokens(response)
            return LLMReply(content=getattr(response, "content", "") or "", status="ok",
                            elapsed_s=time.time() - t0, attempts=attempt, format=fmt,
                            cut_off=isinstance(meta, dict) and meta.get("finish_reason") == "length",
                            tokens_in=t_in, tokens_out=t_out)
        except FutureTimeout:
            return LLMReply(content="", status="timeout", error=f"{timeout_s:g} s",
                            elapsed_s=time.time() - t0, attempts=attempt, format=fmt)
        except Exception as exc:   # any client error: retried, then reported
            if fmt == "json_schema" and _refused(exc):     # ask again as plain text, at once
                runner, fmt, attempt, refused = llm, "text", attempt - 1, True
                continue
            if (cut := _cut_off(exc)) is not None:
                return LLMReply(content=cut, status="ok", elapsed_s=time.time() - t0,
                                attempts=attempt, format=fmt, cut_off=True)
            error = f"{type(exc).__name__}: {exc}"[:300]
            if attempt <= retries:
                time.sleep(backoff_s * attempt)
        finally:
            pool.shutdown(wait=False)
    return LLMReply(content="", status="error", error=error, elapsed_s=time.time() - t0,
                    attempts=attempt, format=fmt)


def _tokens(response) -> tuple[int | None, int | None]:
    """(prompt, completion) tokens of a LangChain reply: usage_metadata, else the OpenAI token_usage."""
    u = getattr(response, "usage_metadata", None)
    if isinstance(u, dict) and u.get("input_tokens") is not None:
        return int(u["input_tokens"]), int(u.get("output_tokens") or 0)
    meta = getattr(response, "response_metadata", None)
    tu = meta.get("token_usage") if isinstance(meta, dict) else None
    if isinstance(tu, dict) and tu.get("prompt_tokens") is not None:
        return int(tu["prompt_tokens"]), int(tu.get("completion_tokens") or 0)
    return None, None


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
        return "cut_off" if raw.startswith(CUTOFF_MARK) else "unreadable"
    return "empty" if answer == [] else "ok"

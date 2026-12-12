"""Record what the explained code reads and returns, without editing it.

patch()  replaces a function wherever it is bound: on its own module, and in every
         loaded module that copied it with `from m import f` (patching only the home
         module misses those). The wrapper keeps __wrapped__, so ref_func shows the
         real source, not the wrapper.
calls    the recorded calls of one patched function, in order: {args, kwargs, result, error, s}.

Typical use in step.py:

    rec = patch(mymod, "load_orders")               # record only
    rec = patch(mymod, "price", before=stage_price) # change an argument in memory (staging)
    ...run the system once...
    last = rec.calls[-1]                            # what it read and returned

before(args, kwargs) -> (args, kwargs) may change the inputs;
after(result, args, kwargs) -> result may change the output. Use them only to stage a
scenario, and record every change with Trace.staged().

Role in the harness: part of the explainer kit. explainer/step.py wraps the harness's functions with these
from outside (through its own `around`, built on replace()), so the harness runs unedited while a step is
recorded.
"""
from __future__ import annotations

import functools
import sys
import time
from types import ModuleType
from typing import Any, Callable


class Recorder:
    """The calls recorded by one patch(): its name and {args, kwargs, result, error, s} per call."""

    def __init__(self, name: str) -> None:
        """An empty record for the patched function `name`."""
        self.name = name
        self.calls: list[dict] = []

    @property
    def last(self) -> dict | None:
        """The last recorded call, or None."""
        return self.calls[-1] if self.calls else None


def patch(owner: ModuleType | type, attr: str, before: Callable | None = None, after: Callable | None = None,
          on_call: Callable[[dict], None] | None = None) -> Recorder:
    """Wrap owner.attr (a module function or a class method) and every module-level alias of it."""
    real = getattr(owner, attr)
    rec = Recorder(f"{getattr(owner, '__name__', owner)}.{attr}")

    @functools.wraps(real)
    def wrapper(*args, **kwargs):
        """The real function between the before / after hooks, with the call recorded."""
        if before:
            args, kwargs = before(args, kwargs)
        call = {"args": args, "kwargs": kwargs, "result": None, "error": None, "t0": time.time()}
        rec.calls.append(call)
        try:
            out = real(*args, **kwargs)
            if after:
                out = after(out, args, kwargs)
            call["result"] = out
            return out
        except Exception as exc:
            call["error"] = repr(exc)
            raise
        finally:
            call["s"] = round(time.time() - call.pop("t0"), 3)
            if on_call:
                on_call(call)

    wrapper.__wrapped__ = real
    setattr(owner, attr, wrapper)
    if isinstance(owner, ModuleType):            # `from owner import attr` copies elsewhere
        for m in list(sys.modules.values()):
            d = getattr(m, "__dict__", None)
            if d and m is not owner:
                for k, v in list(d.items()):
                    if v is real:
                        setattr(m, k, wrapper)
    return rec


def replace(owner: Any, attr: str, value: Any) -> Any:
    """Set owner.attr (and its module-level aliases) to value; return the old value.
    For staging a constant or swapping a client object for a recording one."""
    old = getattr(owner, attr)
    setattr(owner, attr, value)
    if isinstance(owner, ModuleType):
        for m in list(sys.modules.values()):
            d = getattr(m, "__dict__", None)
            if d and m is not owner:
                for k, v in list(d.items()):
                    if v is old and k == attr:
                        setattr(m, k, value)
    return old

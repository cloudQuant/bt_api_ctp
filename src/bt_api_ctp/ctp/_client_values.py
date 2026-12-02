"""Native lifecycle value types for ``bt_api_ctp.ctp.client`` (CTP-Q02-05 / 5.1).

These frozen dataclasses describe *observations* of vendor ``Join`` /
``Release`` / startup attempts.  They hold no state, own no lock, keep no
reference to a native API and have no behaviour beyond ``complete``.  They
were moved out of ``ctp/client.py`` (15,983 lines) so the lifecycle contract
can be read and tested on its own; ``ctp.client`` re-exports the very same
class objects, so ``isinstance``/``type(...) is`` checks and the public import
path keep working unchanged.

Deliberately **not** here: ``_CtpNativeJoinTracker``, the retired-session
registry, the Join/Release observers and the client classes.  Those own locks
and native object lifetime and stay in ``ctp/client.py``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from typing import Literal


@dataclass(frozen=True)
class CtpNativeJoinObservation:
    """Typed observation of the vendor ``Join`` call only.

    ``returned`` means Join returned its interface-thread exit code. It does
    not by itself certify that ``Release`` succeeded or that the process has
    no remaining native threads.
    """

    state: Literal["not_started", "pending", "returned", "failed"]
    return_code: int | None = None
    error_type: str | None = None


@dataclass(frozen=True)
class CtpNativeJoinWaitResult:
    """Result of one bounded wait for a native ``Join`` call to finish."""

    join_call_finished: bool
    observation: CtpNativeJoinObservation


@dataclass(frozen=True)
class CtpNativeStopReceipt:
    """Bounded observation of one exact native API stop attempt."""

    connection_generation: int
    join_required: bool
    join_completed: bool
    native_released: bool
    thread_alive: bool | None
    timed_out: bool

    @property
    def complete(self) -> bool:
        return (
            self.native_released is True
            and (self.join_required is False or self.join_completed is True)
            and self.thread_alive is False
            and self.timed_out is False
        )


@dataclass(frozen=True)
class CtpNativeStartupAttempt:
    """Finite identity and phase for one failed-start API factory attempt."""

    api_attempt_id: str | None
    phase: Literal["preflight_no_owner", "factory_uncertain", "api_created"]
    _client_binding: object = dataclass_field(repr=False, compare=False)


@dataclass(frozen=True)
class CtpNativeStartupStopReceipt:
    """A generation-zero startup cleanup result, separate from session stops."""

    api_attempt_id: str | None
    outcome: Literal[
        "preflight_no_owner",
        "factory_uncertain",
        "api_created_unconfirmed",
        "api_created_released",
    ]
    connection_generation: int
    native_released: bool | None
    join_required: bool
    join_completed: bool
    thread_alive: bool | None
    timed_out: bool
    _client_binding: object = dataclass_field(repr=False, compare=False)

    @property
    def complete(self) -> bool:
        if type(self.connection_generation) is not int or self.connection_generation != 0:
            return False
        if (
            type(self.outcome) is not str
            or type(self.api_attempt_id) not in (str, type(None))
            or type(self.native_released) not in (bool, type(None))
            or type(self.join_required) is not bool
            or type(self.join_completed) is not bool
            or type(self.thread_alive) not in (bool, type(None))
            or type(self.timed_out) is not bool
            or type(self._client_binding) is not object
        ):
            return False
        if self.outcome == "preflight_no_owner":
            return (
                self.api_attempt_id is None
                and self.native_released is None
                and self.join_required is False
                and self.join_completed is True
                and self.thread_alive is False
                and self.timed_out is False
            )
        if self.outcome == "api_created_released":
            return (
                type(self.api_attempt_id) is str
                and re.fullmatch(r"[0-9a-f]{32}", self.api_attempt_id, re.ASCII) is not None
                and type(self.native_released) is bool
                and self.native_released is True
                and (self.join_required is False or self.join_completed is True)
                and self.thread_alive is False
                and self.timed_out is False
            )
        return False


__all__ = [
    "CtpNativeJoinObservation",
    "CtpNativeJoinWaitResult",
    "CtpNativeStartupAttempt",
    "CtpNativeStartupStopReceipt",
    "CtpNativeStopReceipt",
]

"""Run identity: who a run is, and how code inside it can find out.

See ADR-017. This module imports nothing from the runners or plugins, so
either side can depend on it.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterator, Mapping
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from typing import cast

__all__ = ["RunContext", "RunIdentity", "current_run"]


class _Labels(Mapping[str, str]):
    """Read-only copy of a label mapping.

    ``types.MappingProxyType`` can be neither pickled nor deep-copied, which
    would break ``dataclasses.asdict()`` and copying an identity.
    """

    def __init__(self, labels: Mapping[str, str]) -> None:
        self._data = dict(labels)

    def __getitem__(self, key: str) -> str:
        return self._data[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._data)

    def __len__(self) -> int:
        return len(self._data)

    def __repr__(self) -> str:
        return repr(self._data)


@dataclass(frozen=True)
class RunContext:
    """Caller-supplied description of a run, passed as ``context=``.

    ``run_id`` identifies the run; supply a distinct one for each fresh run,
    or leave it ``None`` to have a UUIDv4 string generated.
    ``parent_run_id`` links related runs and ``attempt`` counts from 1.
    ``labels`` are copied into a read-only mapping and treated as opaque.

    Raises:
        ValueError: ``run_id`` is empty, or ``attempt`` is below 1.
        TypeError:  ``attempt`` is not an ``int``, or is a ``bool``.
    """

    run_id: str | None = None
    parent_run_id: str | None = None
    attempt: int = 1
    labels: Mapping[str, str] = field(
        default_factory=dict[str, str], hash=False
    )

    def __post_init__(self) -> None:
        # resolve_multi() reads an empty ID as "none given", so accepting one
        # here would silently record decisions under another ID.
        if self.run_id == "":
            raise ValueError("run_id must not be empty; use None to generate")
        attempt = cast(object, self.attempt)
        if isinstance(attempt, bool) or not isinstance(attempt, int):
            raise TypeError(
                f"attempt must be an int, got {type(attempt).__name__}"
            )
        if attempt < 1:
            raise ValueError(f"attempt must be >= 1, got {attempt}")
        object.__setattr__(self, "labels", _Labels(self.labels))


@dataclass(frozen=True)
class RunIdentity:
    """Resolved identity of a run, as returned by :func:`current_run`.

    Mirrors :class:`RunContext`, except that ``run_id`` is always set.
    ``run_id_generated`` tells whether Ladon generated it.
    """

    run_id: str
    parent_run_id: str | None
    attempt: int
    labels: Mapping[str, str] = field(hash=False)
    run_id_generated: bool

    def __post_init__(self) -> None:
        object.__setattr__(self, "labels", _Labels(self.labels))


@dataclass(frozen=True)
class BoundRun:
    """Internal: a context together with the identity made from it."""

    context: RunContext
    identity: RunIdentity


_current_run: ContextVar[RunIdentity | None] = ContextVar(
    "ladon_current_run", default=None
)


def current_run() -> RunIdentity | None:
    """Return the identity of the run this code is part of, or ``None``.

    Asyncio tasks and ``asyncio.to_thread()`` carry the value over. Work
    submitted to a thread pool does not do so reliably, so submit it under a
    copy of the context: ``pool.submit(contextvars.copy_context().run, work)``.
    """
    return _current_run.get()


def make_identity(context: RunContext | None) -> RunIdentity:
    """Internal: resolve a context, generating a run ID if it has none."""
    if context is None:
        context = RunContext()
    return RunIdentity(
        run_id=(
            str(uuid.uuid4()) if context.run_id is None else context.run_id
        ),
        parent_run_id=context.parent_run_id,
        attempt=context.attempt,
        labels=context.labels,
        run_id_generated=context.run_id is None,
    )


# Not @contextmanager: it assigns exc.__traceback__ on the way out, which turns
# a frozen-dataclass exception from the adapter into FrozenInstanceError.
class _Binding:
    def __init__(self, identity: RunIdentity) -> None:
        self._identity = identity

    def __enter__(self) -> None:
        self._token: Token[RunIdentity | None] = _current_run.set(
            self._identity
        )

    def __exit__(self, *exc_info: object) -> None:
        _current_run.reset(self._token)


def bind_run(identity: RunIdentity) -> _Binding:
    """Internal: make ``identity`` the current run inside the block."""
    return _Binding(identity)


class _RunIdFilter(logging.Filter):
    """Adds ``run_id`` to every record and never drops one."""

    def filter(self, record: logging.LogRecord) -> bool:
        identity = current_run()
        if identity is None:
            record.__dict__.setdefault("run_id", None)
        else:
            # Overwrite: an application's LogRecordFactory may preset
            # run_id=None for a shared formatter.
            record.__dict__["run_id"] = identity.run_id
        return True


# Internal: shared, because a logger ignores a filter it already has.
run_id_filter = _RunIdFilter()

"""Rule for ``post(idempotent=...)``, shared by the four HTTP clients."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from typing import Any


def resolve_idempotent_post(
    idempotent: bool | None, default: bool, data: Any
) -> bool:
    """Return whether this POST may be retried.

    Raises:
        ValueError: The POST may be retried but *data* can be read only once.
    """
    resolved = default if idempotent is None else idempotent
    # A second attempt would send an empty body without any error. This does
    # not depend on ``retries``, so that turning retries on later cannot make
    # working code start to fail.
    if resolved and (
        hasattr(data, "read") or isinstance(data, (Iterator, AsyncIterator))
    ):
        raise ValueError(
            "a retryable POST cannot send a file or an iterator, because it "
            "can be read only once; pass data as bytes, a string or a "
            "mapping, or pass idempotent=False"
        )
    return resolved

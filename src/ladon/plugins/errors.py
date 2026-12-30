"""Error taxonomy for Ladon house plugins.

Each exception maps to a specific runner behaviour. Expansion signals remain
typed because they describe tree completeness; non-fatal Phase-3 exceptions
are recorded independently so one bad leaf does not discard the rest of a run.
"""

from __future__ import annotations

from ..run import RunSnapshot


class PluginError(Exception):
    """Base class for all plugin-level errors."""


class ExpansionNotReadyError(PluginError):
    """The ref is not yet ready to be expanded (e.g. content not live).

    From an expander or a sink it stops the root being processed: leaves
    already admitted finish, the others are skipped. A plugin run continues
    with its next root. ``run_crawl()``, planning, plan execution and their
    async counterparts raise the error again.

    Do not retry during the same run; the ref will be discovered again
    on the next scheduled run.

    ``run_record`` is the record of the run that raised this error. It is
    ``None`` when no run did, for example in planning without a context.
    """

    run_record: RunSnapshot | None = None


class PartialExpansionError(PluginError):
    """The child list was fetched but is incomplete (e.g. a paginated
    response returned fewer items than the declared total).

    Runner behaviour: non-fatal for non-first expanders — the affected
    branch is isolated and recorded in ``RunResult.failures``. Propagates
    unchanged from the first expander. Always fatal from a Sink because
    Phase 3 has no branch to isolate.

    Raise this instead of ``ChildListUnavailableError`` when the HTTP
    response was valid but the payload signals an incomplete result.
    Raise ``ChildListUnavailableError`` when the response could not be
    parsed or the request itself failed.
    """


class ChildListUnavailableError(PluginError):
    """The child list could not be retrieved.

    Raised when the network request succeeded but the response cannot be
    parsed into a usable child list. Fatal from the first expander; from a
    later one the affected branch is skipped.
    Always fatal from a Sink because Phase 3 has no branch to isolate.
    """


class LeafUnavailableError(PluginError):
    """A single leaf ref could not be fetched or parsed.

    Non-fatal. The runner logs the failure, increments leaves_failed,
    and continues to the next leaf.
    """


# ---------------------------------------------------------------------------
# Plugin-use errors NOT recovered from by the runner
# ---------------------------------------------------------------------------
# Unlike the errors above, the runners do not recover from AssetDownloadError.
# If raised from a Sink or Expander it propagates as a fatal error and aborts
# the entire run.  Plugins that need non-fatal asset download handling must
# catch it internally before returning.
# ---------------------------------------------------------------------------


class AssetDownloadError(PluginError):
    """An asset download failed.

    **Not recovered from by the runner** — propagates as a fatal error that
    aborts the run. Plugins requiring non-fatal handling must catch this
    exception internally before returning from the Sink or Expander.
    """

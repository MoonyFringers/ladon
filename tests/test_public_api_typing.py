"""Runtime and strict-type-checking smoke tests for public generic defaults."""

from dataclasses import dataclass
from typing import assert_type
from unittest.mock import MagicMock

from ladon import (
    AsyncOnLeafCallback,
    AsyncOnPlannedLeafCallback,
    CrawlPlan,
    Expansion,
    OnLeafCallback,
    OnPlannedLeafCallback,
    PluginRunResult,
    Ref,
    RunResult,
)
from ladon.networking.protocols import SyncHttpClientProtocol
from ladon.plugins.protocol import Expander


# Static checks: an adapter may use its own ref class. They are here because
# tests/plugins/test_protocol.py turns reportArgumentType off.
@dataclass(frozen=True)
class _OwnRef:
    url: str


class _OwnRefExpander:
    def expand(
        self, ref: object, client: SyncHttpClientProtocol
    ) -> Expansion[None, _OwnRef]:
        return Expansion(None, (_OwnRef("child"),))


class _BareOwnRefExpander:
    def expand(self, ref: object, client: SyncHttpClientProtocol) -> Expansion:
        return Expansion(None, (_OwnRef("child"),))


_own_ref_expander: Expander[object, None, _OwnRef] = _OwnRefExpander()
_bare_own_ref_expander: Expander = _BareOwnRefExpander()


def test_bare_public_generic_symbols_remain_importable() -> None:
    symbols: tuple[object, ...] = (
        Ref,
        Expansion,
        RunResult,
        CrawlPlan,
        PluginRunResult,
        OnLeafCallback,
        OnPlannedLeafCallback,
        AsyncOnLeafCallback,
        AsyncOnPlannedLeafCallback,
    )
    assert all(symbol is not None for symbol in symbols)


def test_expanders_keep_the_type_of_an_own_child_ref() -> None:
    client = MagicMock()
    own = _own_ref_expander.expand("top", client).child_refs[0]
    bare = _bare_own_ref_expander.expand("top", client).child_refs[0]
    assert assert_type(own, _OwnRef) == _OwnRef("child")
    assert assert_type(bare, object) == _OwnRef("child")

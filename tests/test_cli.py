# pyright: reportPrivateUsage=false, reportUnknownMemberType=false
# pyright: reportUnknownVariableType=false
# pyright: reportUnknownParameterType=false
"""Tests for the ladon CLI (ladon.cli)."""

from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from ladon import EmptyDiscovery, Expansion, Ref, RunConfig, RunStatus
from ladon.cli import build_parser, load_plugin_class, main
from ladon.plugins.errors import AssetDownloadError, ExpansionNotReadyError
from ladon.runner import RunResult, run_crawl


class _Plugin:
    name = "cli-test"
    mode = "done"

    def __init__(self, *, client: object) -> None:
        self.source = self
        self.expanders = (self,)
        self.sink = self

    def discover(self, client: object) -> object:
        if self.mode == "discovery_failed":
            raise ValueError("discovery broke")
        if self.mode == "discovery_empty":
            return ()
        if self.mode == "intentional_empty":
            return EmptyDiscovery("nothing today")
        if self.mode == "mixed_roots":
            return (Ref("ready"), Ref("waiting"))
        return (Ref("ready"),)

    def expand(self, ref: object, client: object) -> Expansion:
        if self.mode == "not_ready" or (
            self.mode == "mixed_roots" and str(ref) == str(Ref("waiting"))
        ):
            raise ExpansionNotReadyError("not yet")
        return Expansion(record=object(), child_refs=(Ref("a"), Ref("b")))

    def consume(self, ref: object, client: object) -> object:
        if self.mode == "interrupt":
            raise KeyboardInterrupt()
        if self.mode == "fatal":
            raise AssetDownloadError("fatal")
        if self.mode == "failed" or (
            self.mode == "partial" and str(ref) == str(Ref("a"))
        ):
            raise ValueError("leaf failed")
        return object()


def _record() -> RunResult:
    return run_crawl("http://x.com", _Plugin(client=None), None, RunConfig())  # type: ignore[arg-type]


def _not_ready_exception() -> ExpansionNotReadyError:
    exc = ExpansionNotReadyError("not yet")
    exc.run_record = replace(_record().run_record, status=RunStatus.NOT_READY)
    return exc


# ---------------------------------------------------------------------------
# load_plugin_class
# ---------------------------------------------------------------------------


class TestLoadPluginClass:
    def test_loads_known_class(self) -> None:
        cls = load_plugin_class("ladon.runner:RunConfig")
        from ladon.runner import RunConfig

        assert cls is RunConfig

    def test_missing_colon_exits(self) -> None:
        with pytest.raises(SystemExit):
            load_plugin_class("ladon.runner.RunConfig")

    def test_unknown_module_exits(self) -> None:
        with pytest.raises(SystemExit):
            load_plugin_class("ladon.does_not_exist:Foo")

    def test_unknown_attribute_exits(self) -> None:
        with pytest.raises(SystemExit):
            load_plugin_class("ladon.runner:NoSuchClass")

    def test_multiple_colons_exits(self) -> None:
        """'a:b:c' is ambiguous — must be rejected, not silently misparse."""
        with pytest.raises(SystemExit):
            load_plugin_class("ladon.runner:Run:Config")

    def test_empty_module_path_exits(self) -> None:
        """:ClassName raises ValueError in importlib — must be caught and exit."""
        with pytest.raises(SystemExit):
            load_plugin_class(":ClassName")


# ---------------------------------------------------------------------------
# Argument parser
# ---------------------------------------------------------------------------


class TestParser:
    def test_version_flag_exits_zero(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """argparse action='version' prints and exits 0."""
        parser = build_parser()
        with pytest.raises(SystemExit) as exc_info:
            parser.parse_args(["--version"])
        assert exc_info.value.code == 0
        assert "ladon" in capsys.readouterr().out

    def test_info_command(self) -> None:
        parser = build_parser()
        args = parser.parse_args(["info"])
        assert args.command == "info"

    def test_run_requires_plugin_and_ref(self) -> None:
        parser = build_parser()
        with pytest.raises(SystemExit):
            parser.parse_args(["run"])

    def test_run_with_args(self) -> None:
        parser = build_parser()
        args = parser.parse_args(
            ["run", "--plugin", "pkg:Cls", "--ref", "http://example.com"]
        )
        assert args.command == "run"
        assert args.plugin == "pkg:Cls"
        assert args.ref == "http://example.com"

    def test_respect_robots_txt_defaults_false(self) -> None:
        """--respect-robots-txt must default to False for backward compat."""
        parser = build_parser()
        args = parser.parse_args(
            ["run", "--plugin", "pkg:Cls", "--ref", "http://example.com"]
        )
        assert args.respect_robots_txt is False

    def test_respect_robots_txt_flag_sets_true(self) -> None:
        """Passing --respect-robots-txt must set the flag to True."""
        parser = build_parser()
        args = parser.parse_args(
            [
                "run",
                "--plugin",
                "pkg:Cls",
                "--ref",
                "http://example.com",
                "--respect-robots-txt",
            ]
        )
        assert args.respect_robots_txt is True


# ---------------------------------------------------------------------------
# main() dispatch
# ---------------------------------------------------------------------------


class TestMainDispatch:
    def test_version_prints_version(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with patch("sys.argv", ["ladon", "--version"]):
            with pytest.raises(SystemExit) as exc_info:
                main()
        assert exc_info.value.code == 0
        assert "ladon" in capsys.readouterr().out

    def test_info_prints_version_and_python(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with patch("sys.argv", ["ladon", "info"]):
            main()
        out = capsys.readouterr().out
        assert "ladon" in out
        assert "python" in out

    def test_no_command_exits_nonzero(self) -> None:
        with patch("sys.argv", ["ladon"]):
            with pytest.raises(SystemExit) as exc_info:
                main()
        assert exc_info.value.code != 0

    def test_run_calls_run_crawl(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from ladon.runner import RunResult

        mock_result = RunResult(
            record=None,
            leaves_consumed=3,
            committed=3,
            leaves_failed=0,
            errors=(),
            run_record=replace(_record().run_record, consumed=3, committed=3),
        )

        fake_plugin_cls = MagicMock(return_value=MagicMock())

        with (
            patch(
                "sys.argv",
                [
                    "ladon",
                    "run",
                    "--plugin",
                    "pkg:Cls",
                    "--ref",
                    "http://x.com",
                ],
            ),
            patch("ladon.cli.load_plugin_class", return_value=fake_plugin_cls),
            patch("ladon.runner.run_crawl", return_value=mock_result),
        ):
            # All leaves succeeded — must not raise SystemExit (exit code 0)
            main()

        out = capsys.readouterr().out
        assert "leaves_consumed" in out
        assert "3" in out

    @pytest.mark.parametrize(
        "bad_ref",
        [
            "not-a-url",  # no scheme, no netloc
            "http://",  # scheme present, netloc empty
            "ftp://host/path",  # unsupported scheme
        ],
    )
    def test_run_exits_on_invalid_ref(self, bad_ref: str) -> None:
        """A non-URL --ref or unsupported scheme must be rejected with exit code 1."""
        with (
            patch(
                "sys.argv",
                [
                    "ladon",
                    "run",
                    "--plugin",
                    "pkg:Cls",
                    "--ref",
                    bad_ref,
                ],
            ),
        ):
            with pytest.raises(SystemExit) as exc_info:
                main()
        assert exc_info.value.code == 1

    def test_run_exits_on_plugin_instantiation_failure(self) -> None:
        """Plugin __init__ raising must exit without leaking the HttpClient."""
        exploding_cls = MagicMock(side_effect=RuntimeError("bad config"))

        with (
            patch(
                "sys.argv",
                [
                    "ladon",
                    "run",
                    "--plugin",
                    "pkg:Cls",
                    "--ref",
                    "http://x.com",
                ],
            ),
            patch("ladon.cli.load_plugin_class", return_value=exploding_cls),
        ):
            with pytest.raises(SystemExit) as exc_info:
                main()
        assert exc_info.value.code == 1

    def test_run_exits_1_on_run_crawl_exception(self) -> None:
        """A generic exception from run_crawl must exit with code 1."""
        fake_plugin_cls = MagicMock(return_value=MagicMock())

        with (
            patch(
                "sys.argv",
                [
                    "ladon",
                    "run",
                    "--plugin",
                    "pkg:Cls",
                    "--ref",
                    "http://x.com",
                ],
            ),
            patch("ladon.cli.load_plugin_class", return_value=fake_plugin_cls),
            patch(
                "ladon.runner.run_crawl",
                side_effect=RuntimeError("network failure"),
            ),
        ):
            with pytest.raises(SystemExit) as exc_info:
                main()
        assert exc_info.value.code == 1

    def test_run_exits_75_on_expansion_not_ready(self) -> None:
        """A not-ready record exits with code 75 (retry later)."""

        fake_plugin_cls = MagicMock(return_value=MagicMock())

        with (
            patch(
                "sys.argv",
                [
                    "ladon",
                    "run",
                    "--plugin",
                    "pkg:Cls",
                    "--ref",
                    "http://x.com",
                ],
            ),
            patch("ladon.cli.load_plugin_class", return_value=fake_plugin_cls),
            patch(
                "ladon.runner.run_crawl",
                side_effect=_not_ready_exception(),
            ),
        ):
            with pytest.raises(SystemExit) as exc_info:
                main()
        assert exc_info.value.code == 75

    def test_run_exits_1_when_every_leaf_failed(self) -> None:
        from ladon.runner import RunResult

        mock_result = RunResult(
            record=None,
            leaves_consumed=0,
            committed=0,
            leaves_failed=1,
            errors=("ref[0]: something broke",),
            run_record=replace(
                _record().run_record,
                status=RunStatus.FAILED,
                failed=1,
                consumed=0,
                committed=0,
            ),
        )

        fake_plugin_cls = MagicMock(return_value=MagicMock())

        with (
            patch(
                "sys.argv",
                [
                    "ladon",
                    "run",
                    "--plugin",
                    "pkg:Cls",
                    "--ref",
                    "http://x.com",
                ],
            ),
            patch("ladon.cli.load_plugin_class", return_value=fake_plugin_cls),
            patch("ladon.runner.run_crawl", return_value=mock_result),
        ):
            with pytest.raises(SystemExit) as exc_info:
                main()
        assert exc_info.value.code == 1

    def test_run_exits_1_on_real_sink_consume_exception(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from ladon.plugins.models import Expansion, Ref

        class _Expander:
            def expand(self, ref: object, client: object) -> Expansion:
                return Expansion(record=object(), child_refs=(Ref("leaf-1"),))

        class _Sink:
            def consume(self, ref: object, client: object) -> object:
                raise RuntimeError("leaf parser exploded")

        class _Plugin:
            name = "cli-test-plugin"
            source = object()

            def __init__(self, *, client: object) -> None:
                self.expanders = (_Expander(),)
                self.sink = _Sink()

        with (
            patch(
                "sys.argv",
                [
                    "ladon",
                    "run",
                    "--plugin",
                    "pkg:Cls",
                    "--ref",
                    "http://x.com",
                ],
            ),
            patch("ladon.cli.load_plugin_class", return_value=_Plugin),
            pytest.raises(SystemExit) as exc_info,
        ):
            main()

        assert exc_info.value.code == 1
        assert "leaf parser exploded" in capsys.readouterr().out

    def test_run_exits_1_on_real_sink_asset_download_error(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from ladon.plugins.errors import AssetDownloadError
        from ladon.plugins.models import Expansion, Ref

        class _Expander:
            def expand(self, ref: object, client: object) -> Expansion:
                return Expansion(record=object(), child_refs=(Ref("leaf-1"),))

        class _Sink:
            def consume(self, ref: object, client: object) -> object:
                raise AssetDownloadError("asset download failed")

        class _Plugin:
            name = "cli-test-plugin"
            source = object()

            def __init__(self, *, client: object) -> None:
                self.expanders = (_Expander(),)
                self.sink = _Sink()

        with (
            patch(
                "sys.argv",
                [
                    "ladon",
                    "run",
                    "--plugin",
                    "pkg:Cls",
                    "--ref",
                    "http://x.com",
                ],
            ),
            patch("ladon.cli.load_plugin_class", return_value=_Plugin),
            pytest.raises(SystemExit) as exc_info,
        ):
            main()

        assert exc_info.value.code == 1
        assert "asset download failed" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("command", "mode", "code"),
    [
        ("run", "done", 0),
        ("run", "fatal", 1),
        ("run", "failed", 1),
        ("run", "partial", 2),
        ("run", "not_ready", 75),
        ("run-plugin", "done", 0),
        ("run-plugin", "intentional_empty", 0),
        ("run-plugin", "fatal", 1),
        ("run-plugin", "failed", 1),
        ("run-plugin", "partial", 2),
        ("run-plugin", "mixed_roots", 2),
        ("run-plugin", "discovery_failed", 3),
        ("run-plugin", "discovery_empty", 3),
        ("run-plugin", "not_ready", 75),
    ],
)
def test_real_plugin_outcomes(
    command: str, mode: str, code: int, capsys: pytest.CaptureFixture[str]
) -> None:
    class Plugin(_Plugin):
        pass

    Plugin.mode = mode
    argv = ["ladon", command, "--plugin", "pkg:Plugin"]
    if command == "run":
        argv += ["--ref", "https://example.com"]
    with (
        patch("sys.argv", argv),
        patch("ladon.cli.load_plugin_class", return_value=Plugin),
    ):
        if code:
            with pytest.raises(SystemExit) as exc_info:
                main()
            assert exc_info.value.code == code
        else:
            main()
    captured = capsys.readouterr()
    if mode not in ("fatal",) and not (
        command == "run" and mode == "not_ready"
    ):
        assert captured.out.startswith("status            ")
        for label in (
            "leaves_consumed",
            "leaves_persisted",
            "leaves_failed",
            "errors",
        ):
            assert label in captured.out
        if command == "run-plugin":
            assert "discovered" in captured.out
            assert "roots_started" in captured.out
            assert "roots_not_ready" in captured.out
    if mode == "done":
        roots = (
            "discovered        1\n"
            "roots_started     1\n"
            "roots_not_ready   0\n"
        )
        assert captured.out == (
            "status            done\n"
            + (roots if command == "run-plugin" else "")
            + "leaves_consumed   2\n"
            "leaves_persisted  2\n"
            "leaves_failed     0\n"
            "errors            0\n"
        )
    if mode == "partial":
        roots = (
            "discovered        1\n"
            "roots_started     1\n"
            "roots_not_ready   0\n"
        )
        error = (
            f"consume failed: ref={Ref('a')} error=ValueError: leaf failed"
            if command == "run-plugin"
            else None
        )
        if error is None:
            error = "ref[0] consume failed: leaf failed"
        assert captured.out == (
            "status            partial\n"
            + (roots if command == "run-plugin" else "")
            + "leaves_consumed   1\n"
            "leaves_persisted  1\n"
            "leaves_failed     1\n"
            "errors            1\n"
            f"  - {error}\n"
        )
    if mode == "discovery_empty":
        assert "EmptyDiscovery" in captured.err
    if mode == "mixed_roots":
        assert captured.out == (
            "status            partial\n"
            "discovered        2\n"
            "roots_started     2\n"
            "roots_not_ready   1\n"
            "leaves_consumed   2\n"
            "leaves_persisted  2\n"
            "leaves_failed     0\n"
            "errors            0\n"
        )
        assert "waiting" in captured.err


@pytest.mark.parametrize("command", ["run", "run-plugin"])
def test_interrupt_propagates(command: str) -> None:
    class Plugin(_Plugin):
        mode = "interrupt"

    argv = ["ladon", command, "--plugin", "pkg:Plugin"]
    if command == "run":
        argv += ["--ref", "https://example.com"]
    with (
        patch("sys.argv", argv),
        patch("ladon.cli.load_plugin_class", return_value=Plugin),
        pytest.raises(KeyboardInterrupt),
    ):
        main()


def test_cancelled_record_controls_exit() -> None:
    result = _record()
    result = replace(
        result,
        run_record=replace(result.run_record, status=RunStatus.CANCELLED),
    )
    with (
        patch(
            "sys.argv",
            ["ladon", "run", "--plugin", "p:C", "--ref", "http://x.com"],
        ),
        patch("ladon.cli.load_plugin_class", return_value=_Plugin),
        patch("ladon.runner.run_crawl", return_value=result),
        pytest.raises(SystemExit) as exc_info,
    ):
        main()
    assert exc_info.value.code == 4


def test_plugin_instantiation_closes_client() -> None:
    client = MagicMock()
    with (
        patch("sys.argv", ["ladon", "run-plugin", "--plugin", "p:C"]),
        patch(
            "ladon.cli.load_plugin_class",
            side_effect=None,
            return_value=MagicMock(side_effect=ValueError("bad")),
        ),
        patch("ladon.networking.client.HttpClient", return_value=client),
        pytest.raises(SystemExit) as exc_info,
    ):
        main()
    assert exc_info.value.code == 1
    client.__exit__.assert_called_once()


@pytest.mark.parametrize("command", ["run", "run-plugin"])
def test_exception_refusing_attributes_exits_one(
    command: str, capsys: pytest.CaptureFixture[str]
) -> None:
    class RefusesAttributes(Exception):
        def __setattr__(self, name: str, value: object) -> None:
            raise AttributeError(name)

    class Plugin(_Plugin):
        def expand(self, ref: object, client: object) -> Expansion:
            raise RefusesAttributes("bad")

    argv = ["ladon", command, "--plugin", "p:C"]
    if command == "run":
        argv += ["--ref", "http://x.com"]
    with (
        patch("sys.argv", argv),
        patch("ladon.cli.load_plugin_class", return_value=Plugin),
        pytest.raises(SystemExit) as exc_info,
    ):
        main()
    assert exc_info.value.code == 1
    assert "error: Run failed: bad" in capsys.readouterr().err


def test_run_plugin_lists_failures_of_a_not_ready_root(
    capsys: pytest.CaptureFixture[str],
) -> None:
    class Plugin(_Plugin):
        def consume(self, ref: object, client: object) -> object:
            if str(ref) == str(Ref("a")):
                raise ValueError("leaf failed")
            raise ExpansionNotReadyError("not yet")

    with (
        patch("sys.argv", ["ladon", "run-plugin", "--plugin", "p:C"]),
        patch("ladon.cli.load_plugin_class", return_value=Plugin),
        pytest.raises(SystemExit) as exc_info,
    ):
        main()
    assert exc_info.value.code == 75
    assert (
        "errors            1\n"
        f"  - consume failed: ref={Ref('a')} error=ValueError: leaf failed\n"
    ) in capsys.readouterr().out


def test_run_not_ready_after_a_commit_says_retry(
    capsys: pytest.CaptureFixture[str],
) -> None:
    class Plugin(_Plugin):
        def consume(self, ref: object, client: object) -> object:
            if str(ref) == str(Ref("b")):
                raise ExpansionNotReadyError("not yet")
            return object()

    with (
        patch(
            "sys.argv",
            ["ladon", "run", "--plugin", "p:C", "--ref", "http://x.com"],
        ),
        patch("ladon.cli.load_plugin_class", return_value=Plugin),
        pytest.raises(SystemExit) as exc_info,
    ):
        main()
    assert exc_info.value.code == 2
    assert (
        "error: data not ready — retry later: not yet"
        in capsys.readouterr().err
    )


@pytest.mark.parametrize("command", ["run", "run-plugin"])
@pytest.mark.parametrize("enabled", [False, True])
def test_robots_flag_reaches_client(command: str, enabled: bool) -> None:
    argv = ["ladon", command, "--plugin", "p:C"]
    if command == "run":
        argv += ["--ref", "http://x.com"]
    if enabled:
        argv.append("--respect-robots-txt")
    with (
        patch("sys.argv", argv),
        patch("ladon.cli.load_plugin_class", return_value=_Plugin),
        patch("ladon.networking.client.HttpClient") as client,
    ):
        main()
    assert client.call_args.args[0].respect_robots_txt is enabled


def _run_sample_plugin(
    command: str, encoding: str, module: str, tmp_path: Path
) -> subprocess.CompletedProcess[bytes]:
    """Run the CLI in a subprocess with *module* as ``sample_plugin``."""
    (tmp_path / "sample_plugin.py").write_text(
        module, encoding="utf-8", errors="backslashreplace"
    )
    argv = [
        sys.executable,
        "-c",
        "from ladon.cli import main; main()",
        command,
        "--plugin",
        "sample_plugin:Plugin",
    ]
    if command == "run":
        argv += ["--ref", "https://example.com"]
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(
        (str(tmp_path), str(Path("src").resolve()))
    )
    env["PYTHONIOENCODING"] = encoding
    return subprocess.run(
        argv, env=env, capture_output=True, timeout=15, check=False
    )


@pytest.mark.parametrize("command", ["run", "run-plugin"])
@pytest.mark.parametrize(
    ("encoding", "message", "preamble", "escaped"),
    [
        ("ascii", "café", "", rb"caf\xe9"),
        ("utf-8", "\ud800", "", rb"\ud800"),
        (
            "utf-8",
            "\ud800",
            "import sys\nsys.stdout.reconfigure(encoding='utf-8')\n",
            rb"\ud800",
        ),
    ],
)
def test_stdout_encoding_preserves_exit_code(
    command: str,
    encoding: str,
    message: str,
    preamble: str,
    escaped: bytes,
    tmp_path: Path,
) -> None:
    result = _run_sample_plugin(
        command,
        encoding,
        f"{preamble}"
        "from ladon import Ref, Expansion\n"
        "class Plugin:\n"
        "    name = 'encoding'\n"
        "    def __init__(self, *, client):\n"
        "        self.source = self; self.expanders = (self,); self.sink = self\n"
        "    def discover(self, client): return (Ref('root'),)\n"
        "    def expand(self, ref, client): return Expansion(record=object(), child_refs=(Ref('a'), Ref('b')))\n"
        "    def consume(self, ref, client):\n"
        f"        if ref == Ref('a'): raise ValueError({message!r})\n"
        "        return object()\n",
        tmp_path,
    )
    assert result.returncode == 2, result.stderr.decode(
        "ascii", errors="backslashreplace"
    )
    assert b"status            partial\n" in result.stdout
    assert escaped in result.stdout


@pytest.mark.parametrize("command", ["run", "run-plugin"])
@pytest.mark.parametrize(
    ("encoding", "text", "escaped"),
    [
        ("utf-8", "\ud800", rb"\ud800"),
        ("ascii", "café", rb"caf\xe9"),
    ],
)
def test_stderr_encoding_preserves_exit_code(
    command: str,
    encoding: str,
    text: str,
    escaped: bytes,
    tmp_path: Path,
) -> None:
    result = _run_sample_plugin(
        command,
        "utf-8",
        "import sys\n"
        f"sys.stderr.reconfigure(encoding={encoding!r})\n"
        "from ladon import Ref\n"
        "from ladon.plugins.errors import ExpansionNotReadyError\n"
        "class Plugin:\n"
        "    name = 'encoding'\n"
        "    def __init__(self, *, client):\n"
        "        self.source = self; self.expanders = (self,); self.sink = self\n"
        f"    def discover(self, client): return (Ref({text!r}),)\n"
        "    def expand(self, ref, client):\n"
        f"        raise ExpansionNotReadyError({text!r})\n"
        "    def consume(self, ref, client): return object()\n",
        tmp_path,
    )
    assert result.returncode == 75, result.stderr.decode(
        "ascii", errors="backslashreplace"
    )
    assert escaped in result.stderr

"""Command-line interface for Ladon.

Why this module exists
----------------------
Ladon has no command-line entry point, which means the only way to run a crawl
is to write a Python script that imports and calls the library directly.  This
creates a significant barrier to adoption:

* New users cannot try Ladon without writing code first.
* There is no standard way to invoke a plugin from CI/CD or shell scripts.
* Discoverability suffers — ``pip install ladon && ladon --help`` works for
  most well-known frameworks; Ladon should be no exception.

Design decisions
----------------
* **argparse only** — no Click, Typer, or other CLI library.  The stdlib is
  sufficient for the v1 command surface, and adding a CLI dependency purely for
  syntax sugar would conflict with keeping the CLI's own dependency footprint
  minimal.
* **Dynamic plugin import via dotted path** — ``ladon run --plugin a.b:Class``
  mirrors the pattern used by tools like Gunicorn and Celery.  It lets operators
  specify any importable plugin without Ladon needing to know about it at
  install time, which is essential because site adapters live in separate repos.
* **Structured text output** — ``ladon run`` and ``ladon run-plugin`` print a
  machine-readable summary of the run record.  This makes it easy to grep /
  pipe results in CI without committing to a full JSON serialisation format
  at v1.
* **Version via importlib.metadata** — the version string is kept in exactly
  one place (``pyproject.toml``); importlib.metadata reads it at runtime so
  the CLI never goes out of sync.

Exit codes of ``run`` and ``run-plugin``, taken from the status in the run
record by :func:`ladon.run.exit_code_for`:

* 0: done
* 1: failed; also every error before the run starts
* 2: partial
* 3: discovery failed or empty
* 4: cancelled
* 75: not ready, retry later

argparse exits 2 for wrong usage.
"""

from __future__ import annotations

import argparse
import importlib
import io
import sys
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as pkg_version
from typing import TYPE_CHECKING, Any, NoReturn
from urllib.parse import urlparse

if TYPE_CHECKING:
    from ladon.runner import PluginRunResult, RunResult


def _ladon_version() -> str:
    """Return the Ladon version string.

    Falls back to ``ladon.__version__`` when the package is not installed
    (e.g. running from a source checkout without ``pip install -e .``).
    """
    try:
        return pkg_version("ladon-crawl")
    except PackageNotFoundError:
        from ladon import __version__

        return __version__


def load_plugin_class(dotted: str) -> type[Any]:
    """Import a plugin class from a ``module.path:ClassName`` string.

    Args:
        dotted: Dotted module path followed by ``:`` and the class name,
            e.g. ``mypackage.adapters.example:ExamplePlugin``.

    Returns:
        The loaded class object.

    Raises:
        SystemExit: If the string is malformed, the module cannot be imported,
            or the attribute does not exist on the module.
    """
    if dotted.count(":") != 1:
        _die(
            f"Invalid plugin specifier {dotted!r}. "
            "Expected format: module.path:ClassName"
        )
    module_path, class_name = dotted.split(":", 1)
    try:
        module = importlib.import_module(module_path)
    except (ImportError, ValueError) as exc:
        _die(f"Cannot import module {module_path!r}: {exc}")
    else:
        try:
            return getattr(module, class_name)
        except AttributeError:
            _die(f"Module {module_path!r} has no attribute {class_name!r}")


def _die(message: str) -> NoReturn:
    print(f"error: {message}", file=sys.stderr)
    sys.exit(1)


# ---------------------------------------------------------------------------
# Sub-command handlers
# ---------------------------------------------------------------------------


def _cmd_info(_args: argparse.Namespace) -> None:
    """Print runtime environment information."""
    import platform

    print(f"ladon      {_ladon_version()}")
    print(f"python     {platform.python_version()}")
    print(f"platform   {platform.platform()}")


def _cmd_run(args: argparse.Namespace) -> None:
    """Dynamically import a plugin and run a crawl against *ref*.

    The plugin class must conform to the ``CrawlPlugin`` protocol and must
    accept ``client`` as a keyword argument in its ``__init__`` method — the
    CLI constructs it as ``plugin_cls(client=client)``.  Default
    ``RunConfig`` settings are used; for fine-grained control write a Python
    script that calls ``run_crawl()`` directly.

    Exit codes: see :func:`ladon.run.exit_code_for`.
    """
    ref: str = args.ref
    parsed_ref = urlparse(ref)
    if not parsed_ref.scheme or not parsed_ref.netloc:
        _die(
            f"Invalid --ref URL {ref!r}. "
            "Expected an absolute URL, e.g. https://example.com/catalogue"
        )
    if parsed_ref.scheme not in ("http", "https"):
        _die(
            f"Invalid --ref URL {ref!r}. "
            f"Scheme {parsed_ref.scheme!r} is not supported; use http or https"
        )
    _run(args)


def _cmd_run_plugin(args: argparse.Namespace) -> None:
    """Dynamically import a plugin and run all roots it discovers.

    The plugin class must conform to the ``CrawlPlugin`` protocol and must
    accept ``client`` as a keyword argument in its ``__init__`` method — the
    CLI constructs it as ``plugin_cls(client=client)``.  Default
    ``RunConfig`` settings are used; for fine-grained control write a Python
    script that calls ``run_plugin()`` directly.

    Exit codes: see :func:`ladon.run.exit_code_for`.
    """
    _run(args)


def _run(args: argparse.Namespace) -> None:
    """Run the plugin, print the outcome and exit as the run record says.

    Exit codes are listed in the module docstring; the mapping is
    :func:`ladon.run.exit_code_for`.
    """
    from ladon.networking.client import HttpClient
    from ladon.networking.config import HttpClientConfig
    from ladon.plugins.errors import ExpansionNotReadyError
    from ladon.run import RunSnapshot, exit_code_for
    from ladon.runner import RunConfig, run_crawl, run_plugin

    plugin_cls = load_plugin_class(args.plugin)

    # Lazy imports above keep module-level import cost low and make the
    # handlers independently testable.  Do not hoist them to module level —
    # HttpClient and the runners are only needed when a run sub-command is
    # actually invoked.
    with HttpClient(
        HttpClientConfig(respect_robots_txt=args.respect_robots_txt)
    ) as client:
        # _die() raises SystemExit which propagates through HttpClient.__exit__
        # via BaseException, so the session is always closed even on early exit.
        try:
            plugin = plugin_cls(client=client)
        except Exception as exc:
            _die(f"Failed to instantiate plugin {args.plugin!r}: {exc}")

        try:
            if args.command == "run":
                result = run_crawl(args.ref, plugin, client, RunConfig())
            else:
                result = run_plugin(plugin, client, RunConfig())
        except Exception as exc:
            _escape_unencodable()
            # The exception picks the message, the record alone the exit code.
            if isinstance(exc, ExpansionNotReadyError):
                message = f"data not ready — retry later: {exc}"
            else:
                message = f"Run failed: {exc}"
            record = getattr(exc, "run_record", None)
            if not isinstance(record, RunSnapshot):
                _die(message)
            print(f"error: {message}", file=sys.stderr)
            sys.exit(exit_code_for(record.status))

        _print_result(result)
        code = exit_code_for(result.run_record.status)
        if code:
            sys.exit(code)


def _escape_unencodable() -> None:
    """Make stdout and stderr escape text that they can't encode."""
    # Site text that a stream can't encode must not replace the record's exit
    # code.  Call this after the plugin ran, because a plugin can reconfigure
    # stdout and stderr.
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(errors="backslashreplace")


def _print_result(result: RunResult | PluginRunResult) -> None:
    """Print the summary of a run, and on stderr what needs attention."""
    from ladon.run import RootStatus, RunStatus
    from ladon.runner import PluginRunResult, read_errors

    _escape_unencodable()

    record = result.run_record
    print(f"status            {record.status}")
    if isinstance(result, PluginRunResult):
        print(f"discovered        {record.discovered}")
        print(f"roots_started     {record.roots_started}")
        print(f"roots_not_ready   {record.roots_not_ready}")
        for root in result.roots:
            if root.status is RootStatus.NOT_READY:
                print(f"error: root not ready: {root.ref}", file=sys.stderr)
        # The errors of the result leave out roots that did not return.
        errors: list[str] = []
        for failure in record.failures:
            ref = "" if failure.ref is None else f"ref={failure.ref} "
            errors.append(
                f"{failure.stage} failed: {ref}"
                f"error={failure.exc_type}: {failure.message}"
            )
    else:
        errors = list(read_errors(result))
    if record.status is RunStatus.DISCOVERY_EMPTY:
        print(
            "error: discovery returned no roots; use EmptyDiscovery "
            "for an intentional empty discovery",
            file=sys.stderr,
        )
    print(f"leaves_consumed   {record.consumed}")
    print(f"leaves_persisted  {record.committed}")
    print(f"leaves_failed     {record.failed}")
    print(f"errors            {len(errors)}")
    for err in errors:
        print(f"  - {err}")


# ---------------------------------------------------------------------------
# Argument parser
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ladon",
        description="Ladon — resilient, extensible web crawling framework.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"ladon {_ladon_version()}",
    )

    subparsers = parser.add_subparsers(dest="command")

    # info
    subparsers.add_parser("info", help="Print runtime environment information.")

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--plugin",
        required=True,
        metavar="MODULE:CLASS",
        help=(
            "Dotted import path to the CrawlPlugin class, "
            "e.g. mypackage.adapters:MyPlugin"
        ),
    )
    common.add_argument(
        "--respect-robots-txt",
        action="store_true",
        help=(
            "Honour robots.txt Disallow rules and Crawl-delay directives. "
            "Disabled by default for backward compatibility; "
            "strongly recommended for public-web crawls."
        ),
    )

    # run
    run_parser = subparsers.add_parser(
        "run",
        parents=[common],
        help="Run a crawl using a plugin class.",
        description=(
            "Run a crawl using a plugin class. "
            "Uses default HttpClientConfig settings (30 s timeout, no retries, "
            "no rate limiting, no robots.txt enforcement). "
            "For fine-grained control call run_crawl() directly from Python."
        ),
    )
    run_parser.add_argument(
        "--ref",
        required=True,
        metavar="URL",
        help="Top-level reference URL to pass to the plugin.",
    )
    subparsers.add_parser(
        "run-plugin",
        parents=[common],
        help="Discover and run all roots using a plugin class.",
        description=(
            "Discover and run all roots using a plugin class. "
            "Uses default HttpClientConfig settings (30 s timeout, no retries, "
            "no rate limiting, no robots.txt enforcement). "
            "For fine-grained control call run_plugin() directly from Python."
        ),
    )

    return parser


def main() -> None:
    """Entry point for the ``ladon`` command-line tool."""
    parser = build_parser()
    args = parser.parse_args()

    if args.command == "info":
        _cmd_info(args)
    elif args.command == "run":
        _cmd_run(args)
    elif args.command == "run-plugin":
        _cmd_run_plugin(args)
    else:
        parser.print_help()
        sys.exit(1)

"""Characterization: the ``greenhouse`` CLI command tree, every ``--help`` page and every parameter.

The CLI interface and its ``--help`` text are a frozen public contract (AGENTS.md
"Golden tests"; changing help text is a dedicated ``docs(cli)`` commit), so this module pins:

- the full command tree in registration order (order is what ``--help`` lists);
- the exact ``--help`` output of every group and leaf command, one golden per page
  under ``tests/golden/cli/help/<dotted.command.path>.txt``;
- a JSON golden of every parameter (``tests/golden/cli/params.json``).

Rendering is made width/colour-stable independent of the developer's terminal:
``clean_env`` pins ``COLUMNS=100``/``TERM=dumb``/``NO_COLOR=1``; this module additionally
drops every variable rich/typer consult (``TERMINAL_WIDTH``, ``FORCE_COLOR``, ``LINES``, …)
and resets the import-time constants ``typer.rich_utils.MAX_WIDTH``/``FORCE_TERMINAL``,
which typer reads from the environment once at import.
"""

from __future__ import annotations

import re
from importlib.metadata import version
from typing import TYPE_CHECKING, Any, TypeGuard, cast

import pytest
import rich
import typer.main
import typer.rich_utils
from typer.testing import CliRunner

from golden import assert_golden, assert_golden_json
from greenhouse_cli.main import app

if TYPE_CHECKING:
    from pathlib import Path

    from typer._click import Command, Context, Parameter
    from typer.core import TyperGroup


COMMAND_GROUPS = 13
LEAF_COMMANDS = 64
STABLE_HELP_WIDTH = 100  # COLUMNS pinned by clean_env

PROG = "greenhouse"
HELP_GOLDEN_DIR = "cli/help"
EXPECTED_HELP_PAGES = 77  # 13 groups + 64 leaf commands

# Environment variables rich / typer / click read that would change rendered output.
RENDER_ENV_VARS = (
    "TERMINAL_WIDTH",
    "_TYPER_FORCE_DISABLE_TERMINAL",
    "_TYPER_COMPLETE_TEST_DISABLE_SHELL_DETECTION",
    "TYPER_USE_RICH",
    "FORCE_COLOR",
    "PY_COLORS",
    "CLICOLOR",
    "CLICOLOR_FORCE",
    "GITHUB_ACTIONS",
    "TTY_COMPATIBLE",
    "TTY_INTERACTIVE",
    "JUPYTER_COLUMNS",
    "JUPYTER_LINES",
    "LINES",
)

_VERSION_RE = re.compile(re.escape(version("greenhouse-cli")))


def normalize_version(text: str) -> str:
    """Replace the release-please-managed package version with ``<VERSION>``."""
    return _VERSION_RE.sub("<VERSION>", text)


def help_golden_text(text: str) -> str:
    """Golden form of a help page: version normalized, trailing spaces stripped per line.

    Rich pads every line to the console width with spaces. The repo's pre-commit
    ``trailing-whitespace`` / ``end-of-file-fixer`` hooks would rewrite such a golden on
    commit, so the padding (pure layout, implied by the pinned width) is dropped. Interior
    spacing, line breaks and box drawing are kept byte-for-byte.
    """
    lines = [line.rstrip(" ") for line in normalize_version(text).split("\n")]
    return "\n".join(lines).rstrip("\n") + "\n"


@pytest.fixture
def stable_cli_env(clean_env: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """``clean_env`` plus a render-stable rich/typer setup (width 100, no colour, no terminal)."""
    for name in RENDER_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(typer.rich_utils, "MAX_WIDTH", None)  # width comes from COLUMNS=100
    monkeypatch.setattr(typer.rich_utils, "FORCE_TERMINAL", False)
    monkeypatch.setattr(rich, "_console", None)  # rich's global console caches its width at creation
    return clean_env


# The walk lists and resolves sub-commands without a click context (click's groups ignore it).
_NO_CONTEXT = cast("Context", None)


def walk_commands() -> list[tuple[tuple[str, ...], Command]]:
    """Return ``(path, command)`` for every group and command, depth-first in registration order."""
    root = typer.main.get_command(app)
    found: list[tuple[tuple[str, ...], Command]] = []

    def visit(path: tuple[str, ...], cmd: Command) -> None:
        found.append((path, cmd))
        if is_group(cmd):
            for name in cmd.list_commands(_NO_CONTEXT):
                sub = cmd.get_command(_NO_CONTEXT, name)
                assert sub is not None, name
                visit((*path, name), sub)

    visit((), root)
    return found


def is_group(cmd: Command) -> TypeGuard[TyperGroup]:
    """Return whether a click command is a group (has sub-commands)."""
    return hasattr(cmd, "commands")


def leaf_command_paths() -> list[tuple[str, ...]]:
    """Every invocable leaf command path (used by the JSON-output contract to demand a case per command)."""
    return [path for path, cmd in walk_commands() if not is_group(cmd)]


def golden_name(path: tuple[str, ...]) -> str:
    """Return the golden file name of a command path's help page."""
    return ".".join((PROG, *path)) + ".txt"


def _jsonable(value: object) -> object:
    if value is None or isinstance(value, bool | int | float | str):
        return value
    if isinstance(value, list | tuple):
        return [_jsonable(v) for v in value]
    return f"<{type(value).__name__}:{value!r}>"


_CLICK_TYPE_NAMES = {"bool": "boolean", "int": "int", "float": "float", "str": "str"}
_CLICK_TYPE_CLASSES = {
    "bool": "BoolParamType",
    "int": "IntParamType",
    "float": "FloatParamType",
    "str": "StringParamType",
}
_CLICK_RANGE_CLASSES = {"int": "IntRange", "float": "FloatRange"}


def _click_type(param: Parameter) -> tuple[str, str]:
    """Return the Click-era ``(name, class name)`` of a parameter's type.

    typer 0.29 validates with Pydantic and no longer exposes Click's ``.type``; the golden keeps
    the historical Click vocabulary, derived from the bare annotation and the numeric bounds.
    """
    bare = cast("Any", param).bare_type()
    ranged = getattr(param, "min", None) is not None or getattr(param, "max", None) is not None
    if ranged and bare in _CLICK_RANGE_CLASSES:
        return f"{bare} range", _CLICK_RANGE_CLASSES[bare]
    return _CLICK_TYPE_NAMES.get(bare, bare), _CLICK_TYPE_CLASSES.get(bare, bare)


def describe_param(param: Parameter) -> dict[str, Any]:
    """Describe one click parameter (name, kind, type, default, flags) as JSON."""
    type_name, type_class = _click_type(param)
    return {
        "name": param.name,
        "kind": param.param_type_name,
        "opts": list(param.opts),
        "secondary_opts": list(param.secondary_opts),
        "default": _jsonable(param.default),
        "required": param.required,
        "type": type_name,
        "type_class": type_class,
        "min": _jsonable(getattr(param, "min", None)),
        "max": _jsonable(getattr(param, "max", None)),
        "envvar": _jsonable(param.envvar),
        "is_flag": getattr(param, "is_flag", False),
        "multiple": param.multiple,
        "nargs": param.nargs,
        "hidden": getattr(param, "hidden", False),
        "prompt": _jsonable(getattr(param, "prompt", None)),
        "hide_input": getattr(param, "hide_input", False),
        "is_eager": param.is_eager,
        "expose_value": param.expose_value,
        "help": getattr(param, "help", None),
    }


def describe_command(path: tuple[str, ...], cmd: Command) -> dict[str, Any]:
    """Describe one command and its parameters as JSON for the tree golden."""
    entry: dict[str, Any] = {
        "path": " ".join((PROG, *path)),
        "group": is_group(cmd),
        "help": cmd.help,
        "short_help": cmd.short_help,
        "hidden": cmd.hidden,
        "deprecated": cmd.deprecated,
        "no_args_is_help": cmd.no_args_is_help,
        "params": [describe_param(p) for p in cmd.params],  # declaration order is the contract
    }
    if is_group(cmd):
        entry["invoke_without_command"] = cmd.invoke_without_command
        entry["subcommands"] = cmd.list_commands(_NO_CONTEXT)  # registration order == --help listing order
    return entry


COMMANDS = walk_commands()
runner = CliRunner()


def test_command_tree_has_every_help_page() -> None:
    """The command tree has the pinned number of help pages and groups."""
    assert len(COMMANDS) == EXPECTED_HELP_PAGES
    groups = [p for p, c in COMMANDS if is_group(c)]
    assert len(groups) == COMMAND_GROUPS
    assert len(leaf_command_paths()) == LEAF_COMMANDS


@pytest.mark.usefixtures("stable_cli_env")
def test_params_golden() -> None:
    """Every group/command with its params (name, opts, default, required, type, …) == golden."""
    # Re-walk under the fixture: the completion options depend on env read at get_command() time.
    tree = [describe_command(path, cmd) for path, cmd in walk_commands()]
    assert_golden_json("cli/params.json", tree)


@pytest.mark.usefixtures("stable_cli_env")
@pytest.mark.parametrize("path", [p for p, _ in COMMANDS], ids=lambda p: ".".join((PROG, *p)))
def test_help_page_golden(path: tuple[str, ...]) -> None:
    """``greenhouse <path> --help`` → exit 0, nothing on stderr, stdout == golden."""
    result = runner.invoke(app, [*path, "--help"], prog_name=PROG)
    assert result.exception is None or isinstance(result.exception, SystemExit), result.exception
    assert result.exit_code == 0
    assert result.stderr == ""
    assert result.stdout.endswith("╯\n\n")  # exact tail (one trailing blank line) — the golden drops it
    assert_golden(f"{HELP_GOLDEN_DIR}/{golden_name(path)}", help_golden_text(result.stdout))


@pytest.mark.usefixtures("stable_cli_env")
@pytest.mark.parametrize("path", [p for p, c in COMMANDS if is_group(c)], ids=lambda p: ".".join((PROG, *p)) or PROG)
def test_group_without_args_prints_help_and_exits_0(path: tuple[str, ...]) -> None:
    """A bare group behaves exactly like ``--help``: the same page on stdout, nothing on stderr, exit 0."""
    bare = runner.invoke(app, list(path), prog_name=PROG)
    helped = runner.invoke(app, [*path, "--help"], prog_name=PROG)
    assert bare.exit_code == 0
    assert bare.stderr == ""
    assert bare.stdout == helped.stdout


@pytest.mark.usefixtures("stable_cli_env")
def test_help_is_width_stable_against_hostile_terminal_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """A developer's ``TERMINAL_WIDTH``/``FORCE_COLOR`` must not leak into goldens once the fixture is applied.

    The fixture already deleted the variables; this sets hostile values *after* it and shows that only the
    import-time constants (which the fixture resets) could have carried them — rendering stays identical.
    """
    baseline = runner.invoke(app, ["config", "set", "--help"], prog_name=PROG).stdout
    monkeypatch.setenv("LINES", "7")
    monkeypatch.setenv("_TYPER_FORCE_DISABLE_TERMINAL", "1")
    monkeypatch.setattr(rich, "_console", None)
    again = runner.invoke(app, ["config", "set", "--help"], prog_name=PROG).stdout
    assert again == baseline
    assert "\x1b[" not in baseline  # no ANSI escapes
    assert max(len(line) for line in baseline.splitlines()) <= STABLE_HELP_WIDTH

# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Tests for the method table and its command-line transport ([`terok_util.api`][terok_util.api])."""

from __future__ import annotations

import argparse
import io
import json
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest

from terok_util import ApiError, SetupDowngradeError, SetupRequiredError, WarningEvent, emit
from terok_util.api import Method, MethodTable, api_commands, call, errors_for_people
from terok_util.api_errors import (
    ExpectedMoreError,
    FailedError,
    InvalidParameterError,
    MethodNotFoundError,
)
from terok_util.api_events import events_to
from terok_util.cli_types import CommandTree, LazyHandler

# ── A small API to call ────────────────────────────────────────────


@dataclass(frozen=True)
class Shelf:
    """A shelf of a library."""

    name: str
    books: int
    path: Path


class ShelfNotFoundError(ApiError):
    """No shelf of that name."""


def get_shelf(name: str, *, books: int = 3) -> Shelf:
    """Look up one shelf.

    The second paragraph is not part of the summary.
    """
    if name == "missing":
        raise ShelfNotFoundError(f"no shelf {name!r}", shelf=name)
    if name == "legacy":
        raise SystemExit(f"Unknown shelf {name}")
    if name == "broken":
        raise ZeroDivisionError("division by zero")
    if name == "chatty":
        print("progress for people")
        subprocess.run([sys.executable, "-c", "print('child progress')"], check=True)
    if name == "warned":
        if not emit(WarningEvent(component="shelf", message="dusty")):
            print("warning: dusty", file=sys.stderr)
    return Shelf(name=name, books=books, path=Path("/shelves") / name)


def watch_shelves(names: list[str]) -> Iterator[Shelf]:
    """Report each shelf in turn."""
    for name in names:
        yield get_shelf(name)


TABLE = MethodTable(
    interface="library",
    version="0.1.0",
    methods=(
        Method("GetShelf", get_shelf, errors=(ShelfNotFoundError,)),
        Method("WatchShelves", watch_shelves, streams=True),
    ),
)


def _lines(out: str) -> list[dict]:
    """The JSON objects a call wrote, one per line."""
    return [json.loads(line) for line in out.splitlines()]


# ── Errors and events ──────────────────────────────────────────────


class TestApiError:
    """An error carries a stable name, parameters and an exit code."""

    def test_name_is_the_class_name_without_its_suffix(self) -> None:
        assert ShelfNotFoundError.error_name == "ShelfNotFound"

    def test_a_class_may_keep_its_own_name(self) -> None:
        class RenamedError(ApiError):
            error_name = "OldName"

        assert RenamedError.error_name == "OldName"

    def test_parameters_reach_the_json_form(self) -> None:
        assert ShelfNotFoundError("gone", shelf="a").to_json() == {
            "error": "ShelfNotFound",
            "message": "gone",
            "parameters": {"shelf": "a"},
        }

    def test_setup_errors_keep_their_exit_codes(self) -> None:
        assert (SetupRequiredError.error_name, SetupRequiredError.exit_code) == (
            "SetupRequired",
            3,
        )
        assert (SetupDowngradeError.error_name, SetupDowngradeError.exit_code) == (
            "SetupDowngrade",
            4,
        )
        assert issubclass(SetupRequiredError, RuntimeError)


class TestEvents:
    """emit() reaches the running call's listener, or reports nobody listens."""

    def test_nobody_listens_by_default(self) -> None:
        assert emit(WarningEvent(component="x", message="y")) is False

    def test_a_listener_receives_the_event(self) -> None:
        seen: list[object] = []
        with events_to(seen.append):
            assert emit(WarningEvent(component="x", message="y")) is True
        assert seen == [WarningEvent(component="x", message="y")]
        assert emit(WarningEvent(component="x", message="z")) is False


# ── Methods and the table ──────────────────────────────────────────


class TestMethod:
    """The function's signature is the method's parameters and result."""

    def test_call_takes_a_json_object(self) -> None:
        shelf = TABLE["GetShelf"].call('{"name": "a", "books": 5}')
        assert shelf == Shelf(name="a", books=5, path=Path("/shelves/a"))

    def test_call_takes_a_mapping_and_fills_defaults(self) -> None:
        assert TABLE["GetShelf"].call({"name": "a"}).books == 3

    @pytest.mark.parametrize(
        ("parameters", "culprit"),
        [
            ('{"books": 1}', "name"),
            ('{"name": "a", "colour": "red"}', "colour"),
            ('{"name": "a", "books": "many"}', "books"),
            ("not json", ""),
        ],
    )
    def test_call_refuses_parameters_that_do_not_fit(self, parameters: str, culprit: str) -> None:
        with pytest.raises(InvalidParameterError) as caught:
            TABLE["GetShelf"].call(parameters)
        assert caught.value.parameters == {"parameter": culprit}

    def test_encode_gives_json_ready_data(self) -> None:
        shelf = Shelf(name="a", books=1, path=Path("/shelves/a"))
        assert TABLE["GetShelf"].encode(shelf) == {"name": "a", "books": 1, "path": "/shelves/a"}

    def test_describe_gives_schemas_errors_and_streaming(self) -> None:
        described = TABLE["GetShelf"].describe()
        assert described["description"] == "Look up one shelf."
        assert described["parameters"]["required"] == ["name"]
        assert described["parameters"]["properties"]["books"]["default"] == 3
        assert set(described["result"]["properties"]) == {"name", "books", "path"}
        assert described["errors"] == ["ShelfNotFound"]
        assert described["streams"] is False

    def test_a_stream_describes_one_reply(self) -> None:
        described = TABLE["WatchShelves"].describe()
        assert described["streams"] is True
        assert set(described["result"]["properties"]) == {"name", "books", "path"}

    def test_a_lazy_function_resolves_and_still_needs_type_hints(self) -> None:
        method = Method("Hls", LazyHandler("colorsys:rgb_to_hls"))
        with pytest.raises(TypeError, match="no type hint"):
            method.describe()

    def test_a_function_without_return_annotation_is_refused(self) -> None:
        def untyped(name: str):  # noqa: ANN202 - the missing annotation is the point
            return name

        with pytest.raises(TypeError, match="no return annotation"):
            Method("Untyped", untyped).describe()

    def test_positional_only_parameters_are_refused(self) -> None:
        def positional(name: str, /) -> str:
            return name

        with pytest.raises(TypeError, match="passable by keyword"):
            Method("Positional", positional).describe()


class TestMethodTable:
    """The table looks methods up and describes itself under one version."""

    def test_unknown_method(self) -> None:
        with pytest.raises(MethodNotFoundError) as caught:
            TABLE["Nope"]
        assert caught.value.parameters == {"method": "Nope"}

    def test_a_name_used_twice_is_refused(self) -> None:
        with pytest.raises(ValueError, match="GetShelf"):
            MethodTable("x", "0.1.0", (Method("GetShelf", get_shelf),) * 2)

    def test_describe_lists_methods_errors_and_version(self) -> None:
        described = TABLE.describe()
        assert (described["interface"], described["version"]) == ("library", "0.1.0")
        assert list(described["methods"]) == ["GetShelf", "WatchShelves"]
        assert described["errors"]["ShelfNotFound"] == {
            "description": "No shelf of that name.",
            "exit_code": 1,
        }
        assert {"Failed", "MethodNotFound", "InvalidParameter", "ExpectedMore"} <= set(
            described["errors"]
        )

    def test_describe_is_plain_json(self) -> None:
        assert json.loads(json.dumps(TABLE.describe())) == TABLE.describe()


# ── The command-line transport ─────────────────────────────────────


class TestCall:
    """stdout carries JSON lines only; the exit status comes from the error class."""

    def test_a_result(self, capfd: pytest.CaptureFixture[str]) -> None:
        assert call(TABLE, "GetShelf", '{"name": "a"}') == 0
        out, _ = capfd.readouterr()
        assert _lines(out) == [{"result": {"name": "a", "books": 3, "path": "/shelves/a"}}]

    def test_a_promised_error(self, capfd: pytest.CaptureFixture[str]) -> None:
        assert call(TABLE, "GetShelf", '{"name": "missing"}') == ShelfNotFoundError.exit_code
        out, _ = capfd.readouterr()
        assert _lines(out) == [
            {
                "error": "ShelfNotFound",
                "message": "no shelf 'missing'",
                "parameters": {"shelf": "missing"},
            }
        ]

    def test_an_unknown_method(self, capfd: pytest.CaptureFixture[str]) -> None:
        assert call(TABLE, "Nope") == MethodNotFoundError.exit_code
        assert _lines(capfd.readouterr().out)[0]["error"] == "MethodNotFound"

    def test_system_exit_of_unconverted_code_is_a_failure(
        self, capfd: pytest.CaptureFixture[str]
    ) -> None:
        assert call(TABLE, "GetShelf", '{"name": "legacy"}') == FailedError.exit_code
        assert _lines(capfd.readouterr().out) == [
            {"error": "Failed", "message": "Unknown shelf legacy", "parameters": {}}
        ]

    def test_an_unexpected_exception_is_a_failure_with_its_traceback_on_stderr(
        self, capfd: pytest.CaptureFixture[str]
    ) -> None:
        assert call(TABLE, "GetShelf", '{"name": "broken"}') == FailedError.exit_code
        out, err = capfd.readouterr()
        assert _lines(out)[0]["message"] == "ZeroDivisionError: division by zero"
        assert "Traceback" in err

    def test_output_for_people_goes_to_stderr_even_from_child_processes(
        self, capfd: pytest.CaptureFixture[str]
    ) -> None:
        assert call(TABLE, "GetShelf", '{"name": "chatty"}') == 0
        out, err = capfd.readouterr()
        assert len(_lines(out)) == 1
        assert "progress for people" in err
        assert "child progress" in err

    def test_stdout_is_restored_afterwards(self, capfd: pytest.CaptureFixture[str]) -> None:
        call(TABLE, "GetShelf", '{"name": "a"}')
        print("after the call")
        assert capfd.readouterr().out.endswith("after the call\n")

    def test_a_stream_needs_more(self, capfd: pytest.CaptureFixture[str]) -> None:
        assert call(TABLE, "WatchShelves", '{"names": ["a"]}') == ExpectedMoreError.exit_code
        assert _lines(capfd.readouterr().out)[0]["error"] == "ExpectedMore"

    def test_a_stream_writes_one_result_per_reply(self, capfd: pytest.CaptureFixture[str]) -> None:
        assert call(TABLE, "WatchShelves", '{"names": ["a", "b"]}', more=True) == 0
        lines = _lines(capfd.readouterr().out)
        assert [line["result"]["name"] for line in lines] == ["a", "b"]

    def test_events_are_lines_with_more(self, capfd: pytest.CaptureFixture[str]) -> None:
        assert call(TABLE, "GetShelf", '{"name": "warned"}', more=True) == 0
        out, err = capfd.readouterr()
        assert _lines(out) == [
            {"event": {"kind": "warning", "component": "shelf", "message": "dusty"}},
            {"result": {"name": "warned", "books": 3, "path": "/shelves/warned"}},
        ]
        assert err == ""

    def test_events_go_to_people_without_more(self, capfd: pytest.CaptureFixture[str]) -> None:
        assert call(TABLE, "GetShelf", '{"name": "warned"}') == 0
        out, err = capfd.readouterr()
        assert [list(line) for line in _lines(out)] == [["result"]]
        assert "warning: dusty" in err

    def test_parameters_from_stdin(
        self, capfd: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sys, "stdin", io.StringIO('{"name": "secret"}'))
        assert call(TABLE, "GetShelf", "-") == 0
        assert _lines(capfd.readouterr().out)[0]["result"]["name"] == "secret"


class TestErrorsForPeople:
    """A human command reports an ApiError as error and hint lines, with its exit code."""

    def test_error_and_hint(self, capsys: pytest.CaptureFixture[str]) -> None:
        def hint(error: ApiError) -> str | None:
            return (
                f"look for {error.parameters['shelf']}"
                if error.error_name == "ShelfNotFound"
                else None
            )

        with pytest.raises(SystemExit) as caught, errors_for_people(hint):
            raise ShelfNotFoundError("no shelf 'a'", shelf="a")
        assert caught.value.code == ShelfNotFoundError.exit_code
        assert capsys.readouterr().err == "error: no shelf 'a'\nhint: look for a\n"

    def test_no_hint(self, capsys: pytest.CaptureFixture[str]) -> None:
        with pytest.raises(SystemExit) as caught, errors_for_people():
            raise SetupDowngradeError("newer setup")
        assert caught.value.code == SetupDowngradeError.exit_code
        assert capsys.readouterr().err == "error: newer setup\n"

    def test_other_exceptions_pass(self) -> None:
        with pytest.raises(KeyError), errors_for_people():
            raise KeyError("x")


class TestApiCommands:
    """The ``api`` verb group wires into argparse like any other command tree."""

    @staticmethod
    def _run(argv: list[str], table: MethodTable | str = TABLE) -> int | str | None:
        parser = argparse.ArgumentParser(prog="library")
        CommandTree([api_commands(table)]).wire(parser)
        with pytest.raises(SystemExit) as caught:
            CommandTree.dispatch(parser.parse_args(argv))
            raise SystemExit(0)
        return caught.value.code

    def test_call(self, capfd: pytest.CaptureFixture[str]) -> None:
        assert self._run(["api", "call", "GetShelf", '{"name": "a"}']) == 0
        assert _lines(capfd.readouterr().out)[0]["result"]["name"] == "a"

    def test_call_reports_the_error_status(self, capfd: pytest.CaptureFixture[str]) -> None:
        assert self._run(["api", "call", "GetShelf", '{"name": "missing"}']) == 1
        assert _lines(capfd.readouterr().out)[0]["error"] == "ShelfNotFound"

    def test_call_with_more(self, capfd: pytest.CaptureFixture[str]) -> None:
        argv = ["api", "call", "--more", "WatchShelves", '{"names": ["a"]}']
        assert self._run(argv) == 0
        assert len(_lines(capfd.readouterr().out)) == 1

    def test_describe_from_a_lazy_table(self, capsys: pytest.CaptureFixture[str]) -> None:
        assert self._run(["api", "describe"], table=f"{__name__}:TABLE") == 0
        assert json.loads(capsys.readouterr().out)["version"] == "0.1.0"

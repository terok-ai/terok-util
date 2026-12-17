# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""One method table, several transports: the API a terok package offers programs.

A [`Method`][terok_util.api.Method] is a typed function plus what a client
must know about it: a stable name, the errors it promises and whether it
streams.  The function stays the one definition: its signature gives the
parameters and its return annotation the result.  A
[`MethodTable`][terok_util.api.MethodTable] gathers a package's methods
under one API version.

Each transport derives from the table:

- in-process, a frontend calls the functions;
- on the command line, [`api_commands`][terok_util.api.api_commands] adds
  ``api describe`` and ``api call <Method> '<json>'``, which answers with
  JSON lines on stdout (see [`call`][terok_util.api.call]);
- the human commands render the same results as text, and report a raised
  [`ApiError`][terok_util.api_errors.ApiError] through
  [`errors_for_people`][terok_util.api.errors_for_people].

The module imports pydantic for the codec and the JSON Schema, so it stays
out of the ``terok_util`` barrel: a CLI pays for it only when it runs an
``api`` verb or a method.
"""

from __future__ import annotations

import contextlib
import inspect
import json
import os
import sys
import traceback
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from functools import cached_property
from typing import Any, TextIO, get_args

from pydantic import BaseModel, ConfigDict, TypeAdapter, ValidationError, create_model

from .api_errors import (
    CALL_ERRORS,
    ApiError,
    ExpectedMoreError,
    FailedError,
    InvalidParameterError,
    MethodNotFoundError,
)
from .api_events import events_to
from .cli_types import ArgDef, CommandDef, _resolve_handler

#: Exit status of a call a person interrupted (128 + SIGINT).
_INTERRUPTED = 130
#: Exit status of a call whose reader went away (128 + SIGPIPE).
_READER_GONE = 141
#: Parameters argument that means "read the JSON object from stdin".
_FROM_STDIN = "-"


@dataclass(frozen=True)
class Method:
    """One method of an API: a typed function and what a client must know about it.

    The function's keyword parameters, with their type hints and defaults,
    are the method's parameters; its return annotation is the result.  A
    streaming method returns an iterator, and each item it yields is one
    reply.

    Attributes:
        name: The stable method name, in CamelCase (``ListTasks``).
        function: The function, or a
            [`LazyHandler`][terok_util.cli_types.LazyHandler] that imports
            it on first use.
        errors: The [`ApiError`][terok_util.api_errors.ApiError] classes the
            method promises.  Every call may also raise the
            [call errors][terok_util.api_errors.CALL_ERRORS].
        streams: Whether the method replies more than once.
    """

    name: str
    function: Callable[..., Any]
    errors: tuple[type[ApiError], ...] = ()
    streams: bool = False

    def call(self, parameters: str | Mapping[str, Any] = "{}") -> Any:
        """Validate *parameters* — a JSON object or a mapping — and run the method.

        Raises:
            InvalidParameterError: The parameters do not fit the signature.
        """
        try:
            validated = (
                self._parameters.model_validate_json(parameters)
                if isinstance(parameters, str)
                else self._parameters.model_validate(parameters)
            )
        except ValidationError as exc:
            raise _invalid_parameters(self.name, exc) from None
        return self._function(**{name: getattr(validated, name) for name in self._names})

    def encode(self, reply: Any) -> Any:
        """One reply as JSON-ready data."""
        return self._result.dump_python(reply, mode="json")

    def describe(self) -> dict[str, Any]:
        """The method as ``api describe`` prints it: schemas, errors, streaming."""
        return {
            "description": _summary(self._function),
            "parameters": self._parameters.model_json_schema(),
            "result": self._result.json_schema(),
            "errors": sorted(error.error_name for error in self.errors),
            "streams": self.streams,
        }

    @cached_property
    def _function(self) -> Callable[..., Any]:
        """The function itself, imported when the method is first used."""
        resolve = getattr(self.function, "resolve", None)
        return resolve() if callable(resolve) else self.function

    @cached_property
    def _signature(self) -> inspect.Signature:
        """The function's signature with its string annotations evaluated."""
        return inspect.signature(self._function, eval_str=True)

    @cached_property
    def _names(self) -> tuple[str, ...]:
        """The parameter names, in signature order."""
        return tuple(self._signature.parameters)

    @cached_property
    def _parameters(self) -> type[BaseModel]:
        """A model of the parameters: validates a call and gives its JSON Schema."""
        fields: dict[str, Any] = {}
        for parameter in self._signature.parameters.values():
            if parameter.kind not in (parameter.POSITIONAL_OR_KEYWORD, parameter.KEYWORD_ONLY):
                raise TypeError(f"{self.name}: {parameter.name!r} must be passable by keyword")
            if parameter.annotation is parameter.empty:
                raise TypeError(f"{self.name}: {parameter.name!r} has no type hint")
            default = ... if parameter.default is parameter.empty else parameter.default
            fields[parameter.name] = (parameter.annotation, default)
        return create_model(
            f"{self.name}Parameters", __config__=ConfigDict(extra="forbid"), **fields
        )

    @cached_property
    def _result(self) -> TypeAdapter[Any]:
        """The codec of one reply: the return annotation, or the item type of a stream."""
        annotation = self._signature.return_annotation
        if annotation is self._signature.empty:
            raise TypeError(f"{self.name}: the function has no return annotation")
        if self.streams:
            items = get_args(annotation)
            if not items:
                raise TypeError(f"{self.name}: a stream returns Iterator[<reply>]")
            annotation = items[0]
        return TypeAdapter(annotation)


@dataclass(frozen=True)
class MethodTable:
    """A package's API: its methods under one version.

    The version is the API's own number, independent of the package
    version, and it changes only when the table changes.  Until 1.0.0 a
    breaking change bumps the minor and an addition bumps the patch, so a
    client written against 0.3.1 works with every 0.3.x from 0.3.1 on.

    Attributes:
        interface: The API's name, such as ``terok``.
        version: The API version.
        methods: The methods, in the order ``api describe`` lists them.
    """

    interface: str
    version: str
    methods: tuple[Method, ...]

    def __post_init__(self) -> None:
        """Refuse a table that names one method twice."""
        names = [method.name for method in self.methods]
        if twice := sorted({name for name in names if names.count(name) > 1}):
            raise ValueError(f"{self.interface}: methods named twice: {', '.join(twice)}")

    def __getitem__(self, name: str) -> Method:
        """The method called *name*.

        Raises:
            MethodNotFoundError: The table has no such method.
        """
        for method in self.methods:
            if method.name == name:
                return method
        raise MethodNotFoundError(f"{self.interface} has no method {name!r}", method=name)

    def describe(self) -> dict[str, Any]:
        """The whole table as ``api describe`` prints it."""
        errors = {error for method in self.methods for error in method.errors}
        errors.update(CALL_ERRORS)
        return {
            "interface": self.interface,
            "version": self.version,
            "methods": {method.name: method.describe() for method in self.methods},
            "errors": {
                error.error_name: {"description": _summary(error), "exit_code": error.exit_code}
                for error in sorted(errors, key=lambda error: error.error_name)
            },
        }


def call(table: MethodTable, method: str, parameters: str = "{}", *, more: bool = False) -> int:
    """Run one method for a program and return the exit status.

    stdout carries JSON only, one object per line: ``{"event": …}`` lines
    as they happen when *more* is set, then ``{"result": …}`` — once, or
    once per reply of a streaming method — or a single ``{"error": …}``.
    Whatever the library and its child processes print for people goes to
    stderr, so a client reads stdout and the exit status and never parses
    text.  *parameters* is one JSON object, or ``-`` to read it from stdin,
    which keeps a secret off the command line.
    """
    if parameters == _FROM_STDIN:
        parameters = sys.stdin.read()
    with _stdout_for_json() as out:

        def write(message: dict[str, Any]) -> None:
            print(json.dumps(message, ensure_ascii=False), file=out, flush=True)

        try:
            target = table[method]
            if target.streams and not more:
                raise ExpectedMoreError(f"{method} streams its replies: call it with --more")
            listening = events_to(lambda event: write({"event": _encode_event(event)}))
            with listening if more else contextlib.nullcontext():
                reply = target.call(parameters)
                for item in reply if target.streams else (reply,):
                    write({"result": target.encode(item)})
        except KeyboardInterrupt:
            return _INTERRUPTED
        except BrokenPipeError:
            return _READER_GONE
        except ApiError as exc:
            write(exc.to_json())
            return exc.exit_code
        except SystemExit as exc:
            failure = _failure_from_exit(exc)
            write(failure.to_json())
            return failure.exit_code
        except Exception as exc:  # noqa: BLE001 - a program gets every failure as JSON
            traceback.print_exc()
            failure = FailedError(f"{type(exc).__name__}: {exc}")
            write(failure.to_json())
            return failure.exit_code
    return 0


@contextlib.contextmanager
def errors_for_people(hints: Mapping[str, str] | None = None) -> Iterator[None]:
    """Report a raised [`ApiError`][terok_util.api_errors.ApiError] to a person.

    The message goes to stderr as ``error: …``, followed by ``hint: …``
    when *hints* holds one for the error's name, and the process exits with
    the error's code.  The library names what failed; the frontend keeps
    the remedies in *hints*, because only it knows the commands to suggest.
    """
    try:
        yield
    except ApiError as exc:
        print(f"error: {exc}", file=sys.stderr)
        if hint := (hints or {}).get(exc.error_name):
            print(f"hint: {hint}", file=sys.stderr)
        raise SystemExit(exc.exit_code) from None


def api_commands(table: MethodTable | str, *, name: str = "api") -> CommandDef:
    """The verb group a command line mounts to offer *table* to programs.

    *table* may be a ``"module:attribute"`` path, imported only when one of
    the verbs runs, so mounting the group costs a CLI nothing at start.
    """

    def load() -> MethodTable:
        """The table, imported on first use."""
        return _resolve_handler(table) if isinstance(table, str) else table  # type: ignore[return-value]

    def describe() -> None:
        """Print the method table as JSON."""
        print(json.dumps(load().describe(), indent=2, ensure_ascii=False))

    def run(method: str, parameters: str, more: bool) -> int:
        """Call one method and hand its exit status to the shell."""
        return call(load(), method, parameters, more=more)

    return CommandDef(
        name=name,
        help="The API for programs: JSON in, JSON out",
        children=(
            CommandDef(
                name="describe",
                help="Print the methods, their schemas and errors, and the API version",
                handler=describe,
            ),
            CommandDef(
                name="call",
                help="Call one method and print its result as JSON lines",
                handler=run,
                args=(
                    ArgDef("method", help="The method's name, such as ListTasks"),
                    ArgDef(
                        "parameters",
                        nargs="?",
                        default="{}",
                        help="The parameters as one JSON object; - reads it from stdin",
                    ),
                    ArgDef(
                        "--more",
                        action="store_true",
                        help="Write events as they happen, and every reply of a streaming method",
                    ),
                ),
            ),
        ),
    )


# ── Module-private helpers ─────────────────────────────────────────


@contextlib.contextmanager
def _stdout_for_json() -> Iterator[TextIO]:
    """Keep file descriptor 1 for JSON and send everything else written there to stderr.

    Redirecting the descriptor, not just ``sys.stdout``, also catches the
    child processes the library starts, such as podman and git.
    """
    sys.stdout.flush()
    saved = os.dup(1)
    try:
        os.dup2(2, 1)
        with (
            open(os.dup(saved), "w", encoding="utf-8") as out,
            contextlib.redirect_stdout(sys.stderr),
        ):
            yield out
    finally:
        os.dup2(saved, 1)
        os.close(saved)


def _encode_event(event: Any) -> dict[str, Any]:
    """An event as JSON-ready data, tagged with its kind."""
    return {"kind": event.kind, **TypeAdapter(type(event)).dump_python(event, mode="json")}


def _failure_from_exit(exc: SystemExit) -> FailedError:
    """The error object for library code that still ends with ``SystemExit``."""
    if isinstance(exc.code, str):
        return FailedError(exc.code)
    return FailedError(f"the call ended early with status {exc.code or 0}")


def _invalid_parameters(method: str, exc: ValidationError) -> InvalidParameterError:
    """The error for parameters that do not fit, naming the first one at fault."""
    problems = exc.errors(include_url=False, include_input=False)
    first = ".".join(str(part) for part in problems[0]["loc"]) if problems else ""
    detail = "; ".join(
        f"{'.'.join(str(part) for part in problem['loc']) or 'parameters'}: {problem['msg']}"
        for problem in problems
    )
    return InvalidParameterError(f"{method}: {detail}", parameter=first)


def _summary(obj: Any) -> str:
    """The first paragraph of *obj*'s docstring, on one line."""
    doc = inspect.getdoc(obj) or ""
    return " ".join(doc.split("\n\n", 1)[0].split())

# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Errors a method promises — one shape on every transport.

An [`ApiError`][terok_util.api_errors.ApiError] carries what a client acts on:
a stable name, structured parameters and an exit code.  A person at a shell
reads its message; a program reads its name and parameters; both see the
same exit code.

The module is stdlib-only, so any module of any terok package may raise
these errors without paying for the method machinery in
[`terok_util.api`][terok_util.api].
"""

from __future__ import annotations

from typing import Any, ClassVar


class ApiError(Exception):
    """An error a method promises to its callers.

    The error's name is its class name without the ``Error`` suffix —
    ``SetupRequiredError`` reports as ``SetupRequired``.  A subclass may set
    ``error_name`` itself to keep its public name across a class rename.

    Keyword arguments become the error's parameters: plain JSON values a
    program can act on, such as the project that was not found.

    Attributes:
        error_name: The stable name clients match on.
        exit_code: The process status a command line reports the error with.
        parameters: The error's structured fields.
    """

    error_name: ClassVar[str] = "Api"
    exit_code: ClassVar[int] = 1

    def __init_subclass__(cls, **kwargs: Any) -> None:
        """Name each subclass after itself unless it names itself."""
        super().__init_subclass__(**kwargs)
        if "error_name" not in cls.__dict__:
            cls.error_name = cls.__name__.removesuffix("Error")

    def __init__(self, message: str, **parameters: Any) -> None:
        """Keep *message* for people and *parameters* for programs."""
        super().__init__(message)
        self.parameters = parameters

    def to_json(self) -> dict[str, Any]:
        """The error as a program receives it."""
        return {"error": self.error_name, "message": str(self), "parameters": self.parameters}


class FailedError(ApiError):
    """A call failed in a way its method does not name yet.

    Library code that still ends with ``SystemExit`` reports through this
    error, as does any exception a method did not promise.
    """


class MethodNotFoundError(ApiError):
    """The table has no method of the requested name."""

    exit_code = 2


class InvalidParameterError(ApiError):
    """The call's parameters do not match the method's signature."""

    exit_code = 2


class ExpectedMoreError(ApiError):
    """A streaming method was called without asking for more than one reply."""

    exit_code = 2


#: Errors any call may raise, whatever its method declares.
CALL_ERRORS: tuple[type[ApiError], ...] = (
    FailedError,
    MethodNotFoundError,
    InvalidParameterError,
    ExpectedMoreError,
)

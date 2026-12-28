"""Narrow optional values and catalog selections while checking actual fixture data."""

from typing import TypeVar

T = TypeVar("T")


def required(value: T | None) -> T:
    assert value is not None
    return value


def expect(value: object, kind: type[T]) -> T:
    assert isinstance(value, kind)
    return value

"""Parse startup settings with errors that identify the variable."""

import json
import os


def _read(name, default, parse, expected, valid):
    try:
        value = parse(os.environ.get(name, default))
        if valid(value):
            return value
    except ValueError:
        pass
    raise ValueError(f"{name} must be {expected}")


def integer_setting(name: str, default: int, minimum: int, maximum: int | None = None) -> int:
    expected = f"an integer from {minimum} to {maximum}" if maximum is not None else f"an integer at least {minimum}"
    return _read(name, str(default), int, expected,
                 lambda value: value >= minimum and (maximum is None or value <= maximum))


def decimal_setting(name: str, default: float, minimum: float, maximum: float) -> float:
    return _read(name, str(default), float, f"a number from {minimum} to {maximum}",
                 lambda value: minimum <= value <= maximum)


def object_setting(name: str) -> dict:
    return _read(name, "{}", json.loads, "a JSON object", lambda value: isinstance(value, dict))


def service_port() -> int:
    return integer_setting("PA_PORT", 8000, 1, 65535)

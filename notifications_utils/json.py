from collections.abc import Iterator, Mapping, Sequence
from json import JSONEncoder
from typing import Any, Protocol

from flask.json.provider import DefaultJSONProvider as flask_DefaultJSONProvider
from notifications_python_client.types import StrictJsonType

__all__ = [
    "StrictJsonType",
    "RelaxedJsonType",
    "StrictJsonTopLevelType",
    "JSONNormalizingProtocol",
    "RelaxedContainerJSONEncodingMixin",
    "RelaxedContainerJSONEncoder",
    "RelaxedContainerJSONEncoder",
]


type RelaxedJsonType = None | bool | int | float | str | Sequence["RelaxedJsonType"] | Mapping[str, "RelaxedJsonType"]


type StrictJsonTopLevelType = None | bool | int | float | str | list[Any] | tuple[Any, ...] | dict[str, Any]


class JSONNormalizingProtocol(Protocol):
    """
    A class that uses a `default` method to normalize a python object into an easily
    JSON-serializable type, e.g. JSONEncoder or flask DefaultJSONProvider
    """

    def default(self, obj: Any) -> StrictJsonTopLevelType:
        raise NotImplementedError


class RelaxedContainerJSONEncodingMixin:
    """
    Can be mixed in with any JSONNormalizingProtocol class to make it turn (almost) any
    encountered Sequence into a tuple and any Mapping into a plain dict.
    """

    def default(self: JSONNormalizingProtocol, obj: RelaxedJsonType) -> StrictJsonTopLevelType:
        match obj:
            case Sequence() if not isinstance(obj, bytes):  # not str because those have already been handled
                return tuple(obj)
            case Mapping():
                return dict(obj)

        return super().default(obj)  # type: ignore[safe-super]


class RelaxedContainerJSONEncoder(RelaxedContainerJSONEncodingMixin, JSONEncoder):
    def encode(self, obj: RelaxedJsonType) -> str:
        return super().encode(obj)

    def iterencode(self, obj: RelaxedJsonType, _one_shot: bool = False) -> Iterator[str]:
        return super().iterencode(obj, _one_shot)


class FlaskRelaxedContainerJSONProvider(RelaxedContainerJSONEncodingMixin, flask_DefaultJSONProvider):
    pass

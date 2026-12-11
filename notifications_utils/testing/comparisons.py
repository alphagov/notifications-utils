import re
from re import Pattern
from types import MappingProxyType


class RestrictedAny:
    """
    Analogous to mock.ANY, this class takes an arbitrary callable in its constructor and the returned instance will
    appear to "equal" anything that produces a truthy result when passed as an argument to the ``condition`` callable.

    Useful when wanting to assert the contents of a larger structure but be more flexible for certain members, e.g.

    # only care that second number is odd
    >>> (4, 5, 6,) == (4, RestrictedAny(lambda x: x % 2), 6,)
    True
    >>> (4, 9, 6,) == (4, RestrictedAny(lambda x: x % 2), 6,)
    True
    """

    def __init__(self, condition):
        self._condition = condition

    def __eq__(self, other):
        return self._condition(other)

    def __repr__(self):
        return f"{self.__class__.__name__}({self._condition})"

    def __hash__(self):
        return None


class AnyInstanceOf(RestrictedAny):
    """
    Instance will appear to "equal" any object whose class matches, or is a subclass of, the constructor-supplied
    ``class_``
    """

    def __init__(self, *classes):
        self._condition = lambda instance: isinstance(instance, tuple(classes))


class AnySupersetOf(RestrictedAny):
    """
    Instance will appear to "equal" any dictionary-like object that is a "superset" of the the constructor-supplied
    ``subset_dict``, i.e. will ignore any keys present in the dictionary in question but missing from the reference
    dict. e.g.

    >>> [{"a": 123, "b": 456, "less": "predictabananas"}, 789] == [AnySupersetOf({"a": 123, "b": 456}), 789]
    True
    """

    def __init__(self, subset_dict):
        # take an immutable dict copy of supplied dict-like object
        self._subset_dict = MappingProxyType(dict(subset_dict))

    def _condition(self, other):
        return self._subset_dict == {k: v for k, v in other.items() if k in self._subset_dict}

    def __repr__(self):
        return f"{self.__class__.__name__}({self._subset_dict})"


class AnyStringMatching(RestrictedAny):
    """
    Instance will appear to "equal" any string that matches the constructor-supplied regex pattern

    >>> {"a": "Metempsychosis", "b": "c"} == {"a": AnyStringMatching(r"m+.+psycho.*", flags=re.I), "b": "c"}
    True
    """

    _coerce: bool
    _regex: Pattern

    def __init__(self, *args, **kwargs):
        """
        Construct an instance which will equal any string matching the supplied regex pattern. Supports all arguments
        recognized by ``re.compile``, alternatively accepts an existing regex pattern object as a single argument.
        """
        self._coerce = kwargs.pop("coerce", False)
        self._regex = args[0] if len(args) == 1 and isinstance(args[0], Pattern) else re.compile(*args, **kwargs)

    def _condition(self, other) -> bool:
        if not isinstance(other, str | bytes):
            if self._coerce:
                other = str(other)
            else:
                return False

        return bool(self._regex.match(other))

    def __repr__(self):
        return f"{self.__class__.__name__}({self._regex})"


class AnyAsStrEq(RestrictedAny):
    """
    Instance will appear to "equal" any other object with an equal __str__() representation.

    >>> 1234 == AnyAsStrEq("1234")
    True
    >>> "1234" == AnyAsStrEq(1234)
    True
    """

    _ref_str: str

    def __init__(self, reference):
        self._ref_str = str(reference)

    def _condition(self, other) -> bool:
        return str(other) == self._ref_str

    def __repr__(self):
        return f"{self.__class__.__name__}({self._ref_str!r})"


class ExactIdentity(RestrictedAny):
    """
    Instance will appear to "equal" only to the exact object supplied at construction time.

    >>> x = []
    >>> (7, ExactIdentity(x),) == (7, x,)
    True
    >>> (7, ExactIdentity(x),) == (7, [],)
    False
    """

    def __init__(self, reference_object):
        self._reference_object = reference_object
        super().__init__(lambda other: self._reference_object is other)

    def __repr__(self):
        return f"{self.__class__.__name__}({self._reference_object!r} @ {hex(id(self._reference_object))})"

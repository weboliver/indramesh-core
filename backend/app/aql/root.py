"""Root classification for a statement that may parse in either AQL form.

D-09: the root type of the parse tree is the discriminator on every internal
AQL route. Only a *successful* parse of the other form triggers a route hint;
a typo stays an ``AQLParseError`` with its line and column intact.
"""

from lark import Tree

from app.aql.errors import AQLParseError
from app.aql.parser import parse

_OTHER_START = {"query": "aggregate", "aggregate": "query"}


def classify_statement(text: str, *, preferred: str = "query") -> tuple[str, Tree]:
    """Answer the parse root of ``text`` as ``(root, tree)``.

    Tries ``preferred`` first. On an ``AQLParseError`` it tries the other
    start; only when that start actually parses is the other root answered.
    When neither parses, the preferred attempt's error is re-raised — its
    line, column and message stay the honest answer, never a route hint.

    An ``AQLValidationError`` from either attempt propagates unchanged: the
    text did parse in that form and broke a limit (length, depth, condition
    count), so the limit text is the honest answer.

    Raises:
        ValueError: ``preferred`` is neither ``"query"`` nor ``"aggregate"``
            (a programmer error, not user input).
    """
    try:
        other = _OTHER_START[preferred]
    except KeyError:
        raise ValueError(
            f"preferred must be 'query' or 'aggregate', got {preferred!r}"
        ) from None

    try:
        return preferred, parse(text, start=preferred)
    except AQLParseError as original:
        try:
            tree = parse(text, start=other)
        except AQLParseError:
            raise original from None
        return other, tree

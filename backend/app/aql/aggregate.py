"""Transform the parsed AGGREGATE statement into aggregation arguments.

A pure tree transformer: it maps one parsed ``aggregate`` tree onto exactly the
values the existing aggregation seam consumes — ``metrics``, the one metric
attribute name, ``group_by``, ``date_unit`` and a synthetic ``query`` scope tree
for the WHERE expression. It resolves no names and builds no SQL; the resolver
and ``group_objects`` own both (329 D-08).
"""

from dataclasses import dataclass

from lark import Token, Tree

from app.aql.errors import AQLValidationError

_ORDER_BY_REJECTION = (
    "AGGREGATE does not take ORDER BY: the bucket order is the aggregation "
    "contract's, not the statement's. Sort the returned buckets on the client."
)


@dataclass(frozen=True)
class AggregateStatement:
    """The aggregation arguments a statement compiles to.

    ``metrics`` is in written order and never contains ``count`` (D-02);
    ``metric_attribute`` is the attribute name exactly as typed (or ``None``
    when no metric function was written); ``group_by`` uses the group
    vocabulary (``name``/``created``/``updated`` or ``attr:<name>``);
    ``date_unit`` is the lowercased PER unit; ``scope_tree`` is a synthetic
    ``query`` tree for the WHERE expression, with no children when the
    statement has no WHERE — the caller owns that empty-tree branch.
    """

    metrics: list[str]
    metric_attribute: str | None
    group_by: str | None
    date_unit: str | None
    scope_tree: Tree


def _child(tree: Tree, name: str) -> Tree | None:
    """First direct child of ``tree`` whose rule name is ``name``, or ``None``."""
    for child in tree.children:
        if isinstance(child, Tree) and child.data == name:
            return child
    return None


def transform_aggregate(tree: Tree) -> AggregateStatement:
    """Map one parsed ``aggregate`` tree onto the aggregation arguments."""
    # D-04: the grammar accepts ORDER BY so the caller gets this reason and a
    # validation envelope instead of a generic parse error.
    if _child(tree, "order_by") is not None:
        raise AQLValidationError(_ORDER_BY_REJECTION)

    metrics: list[str] = []
    metric_attribute: str | None = None
    projection = _child(tree, "projection")
    if projection is not None:
        for call in projection.children:
            if not isinstance(call, Tree) or call.data != "metric_call":
                # A `count_call` contributes no metric function: `total` is
                # always part of the answer (D-02).
                continue
            # The STRING token keeps its quotes; strip exactly the first and
            # last character to keep the name as typed (D-05).
            attribute = str(call.children[1])[1:-1]
            if metric_attribute is None:
                metric_attribute = attribute
            elif attribute != metric_attribute:
                # D-05: never silently narrow to the first attribute in written
                # order — multi-attribute metrics are out of scope. Duplicate
                # *functions* over the same attribute stay the service's
                # rejection (`metrics: duplicate metric '<name>'`).
                raise AQLValidationError(
                    "AGGREGATE metrics must all read one attribute; got "
                    f"'{metric_attribute}' and '{attribute}'. Multi-attribute "
                    "metrics are not supported."
                )
            metrics.append(str(call.children[0]).lower())

    group_by: str | None = None
    date_unit: str | None = None
    aggregate_by = _child(tree, "aggregate_by")
    if aggregate_by is not None:
        group_key = _child(aggregate_by, "group_key")
        if group_key is not None:
            key_token = group_key.children[0]
            if isinstance(key_token, Token) and key_token.type == "STRING":
                # A quoted key is an attribute name; the group vocabulary of
                # 329 D-08 spells it `attr:<name>`, preserved character-exactly.
                group_by = "attr:" + str(key_token)[1:-1]
            else:
                group_by = str(key_token)
        unit_node = _child(aggregate_by, "date_unit")
        if unit_node is not None:
            date_unit = str(unit_node.children[0]).lower()

    where = _child(tree, "aggregate_where")
    if where is not None and where.children:
        scope_tree = Tree("query", [where.children[0]])
    else:
        scope_tree = Tree("query", [])

    return AggregateStatement(
        metrics=metrics,
        metric_attribute=metric_attribute,
        group_by=group_by,
        date_unit=date_unit,
        scope_tree=scope_tree,
    )

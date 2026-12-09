"""The org-scoping join shared by every document query.

A document hangs off exactly one vertex -- a ``Project``, a
``ProjectType``, a ``User``, or an ``Agent`` -- and has a
``BELONGS_TO`` edge to its organization. That edge is the authorization
boundary for documents: a query that does not match it returns another
organization's document.
A user document stays in its organization when the user leaves it, and
when the user is deleted (then it has no attachment).

That made it worth having in one place. Callers concatenate a fragment
with their own ``RETURN``/``WITH`` tail:

    query = _document_scope.BY_ID + 'RETURN d.created_by AS created_by'

Both fragments leave ``d`` (the document) and ``p``/``pt``/``u`` (the
attachment candidates, at most one non-null; all null for an agent
document and for the document of a deleted user) in scope, end in a
``WHERE`` clause that callers can extend with ``AND``, and require an
``org_slug`` parameter -- plus ``document_id`` for :data:`BY_ID`.
"""

import typing

# The organization and the three attachment kinds. The ``WHERE`` only
# gives callers a clause to extend with ``AND``. Everything above it
# differs only in how the document itself is matched.
_ATTACHMENT_TAIL: typing.LiteralString = """
    MATCH (d)-[:BELONGS_TO]->(:Organization {{slug: {org_slug}}})
    OPTIONAL MATCH (d)-[:ATTACHED_TO]->(p:Project)
    OPTIONAL MATCH (d)-[:ATTACHED_TO]->(pt:ProjectType)
    OPTIONAL MATCH (d)-[:ATTACHED_TO]->(u:User)
    WITH d, p, pt, u
    WHERE d IS NOT NULL
"""

#: One document by id, scoped to the org. Needs ``document_id``.
BY_ID: typing.LiteralString = (
    '\n    MATCH (d:Document {{id: {document_id}}})' + _ATTACHMENT_TAIL
)

#: Every document in the org.
ALL_IN_ORG: typing.LiteralString = (
    '\n    MATCH (d:Document)' + _ATTACHMENT_TAIL
)

#: Appended when only the document itself is needed downstream. The
#: attachment candidates have served their purpose as a guard, and
#: dropping them collapses the row-per-candidate fan-out.
DISTINCT_DOCUMENT: typing.LiteralString = '    WITH DISTINCT d\n'

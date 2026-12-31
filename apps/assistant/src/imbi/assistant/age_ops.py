"""AGE operations for AI assistant conversations and messages."""

import datetime
import json
import logging
import typing
import uuid

from imbi.assistant import models
from imbi.common import graph

LOGGER = logging.getLogger(__name__)


async def create_conversation(
    db: graph.Graph,
    user_email: str,
    org_id: str,
    model: str,
    ai_model_id: str | None = None,
) -> models.Conversation:
    """Create a new conversation in an organization. ``ai_model_id`` is
    the AIModel node of ``model``, when it is a catalog model."""
    now = datetime.datetime.now(datetime.UTC)
    conversation = models.Conversation(
        id=str(uuid.uuid4()),
        user_email=user_email,
        org_id=org_id,
        created_at=now,
        updated_at=now,
        model=model,
        ai_model_id=ai_model_id,
    )
    create_query = """
    CREATE (c:Conversation {{
        id: {id},
        user_email: {user_email},
        org_id: {org_id},
        title: {title},
        created_at: {created_at},
        updated_at: {updated_at},
        model: {model},
        ai_model_id: {ai_model_id},
        is_archived: {is_archived}
    }})
    RETURN c
    """
    params = {
        'id': conversation.id,
        'user_email': user_email,
        'org_id': org_id,
        'title': conversation.title,
        'created_at': now.isoformat(),
        'updated_at': now.isoformat(),
        'model': model,
        'ai_model_id': ai_model_id,
        'is_archived': False,
    }
    await db.execute(create_query, params, ['c'])

    # Link to user if they exist (separate query to
    # avoid FOREACH which AGE does not support).
    link_query = """
    MATCH (u:User {{email: {user_email}}})
    MATCH (c:Conversation {{id: {id}}})
    CREATE (u)-[:HAS_CONVERSATION]->(c)
    RETURN u.email AS email
    """
    await db.execute(
        link_query,
        {'user_email': user_email, 'id': conversation.id},
        ['email'],
    )

    LOGGER.info(
        'Created conversation %s for user %s',
        conversation.id,
        user_email,
    )
    return conversation


async def get_conversation(
    db: graph.Graph,
    conversation_id: str,
    user_email: str,
    org_id: str,
) -> models.Conversation | None:
    """Get a conversation by ID, enforcing user ownership and the
    organization."""
    query = """
    MATCH (c:Conversation {{id: {id},
                            user_email: {user_email},
                            org_id: {org_id}}})
    RETURN c
    """
    records = await db.execute(
        query,
        {'id': conversation_id, 'user_email': user_email, 'org_id': org_id},
        ['c'],
    )
    if not records:
        return None

    data = graph.parse_agtype(records[0]['c'])
    return models.Conversation(**data)


async def list_conversations(
    db: graph.Graph,
    user_email: str,
    org_id: str,
    limit: int = 20,
    offset: int = 0,
    include_archived: bool = False,
) -> list[models.Conversation]:
    """List the conversations of a user in an organization."""
    if include_archived:
        query = """
        MATCH (c:Conversation {{user_email: {user_email},
                                org_id: {org_id}}})
        RETURN c
        ORDER BY c.updated_at DESC
        """
    else:
        query = """
        MATCH (c:Conversation {{user_email: {user_email},
                                org_id: {org_id},
                                is_archived: false}})
        RETURN c
        ORDER BY c.updated_at DESC
        """
    # AGE does not support parameterized SKIP/LIMIT, so we
    # fetch all and slice in Python.
    records = await db.execute(
        query,
        {'user_email': user_email, 'org_id': org_id},
        ['c'],
    )
    conversations: list[models.Conversation] = []
    for record in records[offset : offset + limit]:
        data = graph.parse_agtype(record['c'])
        conversations.append(models.Conversation(**data))
    return conversations


async def add_message(
    db: graph.Graph,
    conversation_id: str,
    role: typing.Literal['user', 'assistant'],
    content: str,
    tool_use: list[dict[str, typing.Any]] | None = None,
    tool_results: (list[dict[str, typing.Any]] | None) = None,
    token_usage: dict[str, int] | None = None,
    server_tool_blocks: list[dict[str, typing.Any]] | None = None,
) -> models.Message:
    """Add a message to a conversation."""
    now = datetime.datetime.now(datetime.UTC)
    msg_id = str(uuid.uuid4())

    query = """
    MATCH (c:Conversation {{id: {conversation_id}}})
    SET c.updated_at = {created_at}
    WITH c
    OPTIONAL MATCH (c)-[:CONTAINS]->(existing:Message)
    WITH c, coalesce(max(existing.sequence), -1) + 1
         AS seq
    CREATE (m:Message {{
        id: {id},
        conversation_id: {conversation_id},
        role: {role},
        content: {content},
        tool_use: {tool_use},
        tool_results: {tool_results},
        server_tool_blocks: {server_tool_blocks},
        created_at: {created_at},
        sequence: seq,
        token_usage: {token_usage}
    }})
    CREATE (c)-[:CONTAINS]->(m)
    RETURN m.sequence AS sequence
    """
    records = await db.execute(
        query,
        {
            'id': msg_id,
            'conversation_id': conversation_id,
            'role': role,
            'content': content,
            'tool_use': (json.dumps(tool_use) if tool_use else None),
            'tool_results': (
                json.dumps(tool_results) if tool_results else None
            ),
            'created_at': now.isoformat(),
            'token_usage': (json.dumps(token_usage) if token_usage else None),
            'server_tool_blocks': (
                json.dumps(server_tool_blocks) if server_tool_blocks else None
            ),
        },
        ['sequence'],
    )

    if not records:
        raise ValueError(f'Conversation not found: {conversation_id}')
    sequence = graph.parse_agtype(records[0]['sequence'])

    return models.Message(
        id=msg_id,
        conversation_id=conversation_id,
        role=role,
        content=content,
        tool_use=tool_use,
        tool_results=tool_results,
        server_tool_blocks=server_tool_blocks,
        created_at=now,
        sequence=sequence,
        token_usage=token_usage,
    )


async def get_messages(
    db: graph.Graph,
    conversation_id: str,
    limit: int = 200,
) -> list[models.Message]:
    """Get messages for a conversation ordered by sequence."""
    query = """
    MATCH (m:Message {{conversation_id:
                       {conversation_id}}})
    RETURN m
    ORDER BY m.sequence ASC
    """
    records = await db.execute(
        query,
        {'conversation_id': conversation_id},
        ['m'],
    )

    messages: list[models.Message] = []
    for record in records[:limit]:
        data = graph.parse_agtype(record['m'])
        for field in (
            'tool_use',
            'tool_results',
            'server_tool_blocks',
            'token_usage',
        ):
            if isinstance(data.get(field), str):
                data[field] = json.loads(data[field])
        messages.append(models.Message(**data))
    return messages


async def count_messages(
    db: graph.Graph,
    conversation_id: str,
) -> int:
    """Count messages in a conversation."""
    query = """
    MATCH (m:Message {{conversation_id:
                       {conversation_id}}})
    RETURN count(m) AS cnt
    """
    records = await db.execute(
        query,
        {'conversation_id': conversation_id},
        ['cnt'],
    )
    if not records:
        return 0
    return graph.parse_agtype(records[0]['cnt']) or 0


async def update_conversation_title(
    db: graph.Graph,
    conversation_id: str,
    user_email: str,
    org_id: str,
    title: str,
) -> bool:
    """Update a conversation's title."""
    now = datetime.datetime.now(datetime.UTC)
    query = """
    MATCH (c:Conversation {{id: {id},
                            user_email: {user_email},
                            org_id: {org_id}}})
    SET c.title = {title},
        c.updated_at = {updated_at}
    RETURN c.id AS id
    """
    records = await db.execute(
        query,
        {
            'id': conversation_id,
            'user_email': user_email,
            'org_id': org_id,
            'title': title,
            'updated_at': now.isoformat(),
        },
        ['id'],
    )
    return bool(records)


async def archive_conversation(
    db: graph.Graph,
    conversation_id: str,
    user_email: str,
    org_id: str,
) -> bool:
    """Archive a conversation."""
    now = datetime.datetime.now(datetime.UTC)
    query = """
    MATCH (c:Conversation {{id: {id},
                            user_email: {user_email},
                            org_id: {org_id}}})
    SET c.is_archived = true,
        c.updated_at = {updated_at}
    RETURN c.id AS id
    """
    records = await db.execute(
        query,
        {
            'id': conversation_id,
            'user_email': user_email,
            'org_id': org_id,
            'updated_at': now.isoformat(),
        },
        ['id'],
    )
    return bool(records)


async def delete_conversation(
    db: graph.Graph,
    conversation_id: str,
    user_email: str,
    org_id: str,
) -> bool:
    """Delete a conversation and all its messages."""
    # Check existence first — count after DETACH DELETE
    # is undefined in openCypher / AGE.
    check = """
    MATCH (c:Conversation {{id: {id},
                            user_email: {user_email},
                            org_id: {org_id}}})
    RETURN c.id AS id
    """
    params = {
        'id': conversation_id,
        'user_email': user_email,
        'org_id': org_id,
    }
    found = await db.execute(check, params, ['id'])
    if not found:
        return False

    delete_query = """
    MATCH (c:Conversation {{id: {id},
                            user_email: {user_email},
                            org_id: {org_id}}})
    OPTIONAL MATCH (c)-[:CONTAINS]->(m:Message)
    DETACH DELETE c, m
    RETURN 1 AS ok
    """
    await db.execute(delete_query, params, ['ok'])
    LOGGER.info(
        'Deleted conversation %s for user %s',
        conversation_id,
        user_email,
    )
    return True


async def get_current_conversation(
    db: graph.Graph,
    user_email: str,
    org_id: str,
) -> models.Conversation | None:
    """Get the conversation of the organization that the user has
    open in every browser."""
    query = """
    MATCH (c:Conversation {{user_email: {user_email},
                            org_id: {org_id},
                            is_current: true}})
    RETURN c
    """
    records = await db.execute(
        query, {'user_email': user_email, 'org_id': org_id}, ['c']
    )
    if not records:
        return None
    return models.Conversation(**graph.parse_agtype(records[0]['c']))


async def set_current_conversation(
    db: graph.Graph,
    user_email: str,
    org_id: str,
    conversation_id: str | None,
) -> None:
    """Make ``conversation_id`` the user's only current conversation
    in the organization.

    ``None`` clears the flag, so every browser shows a new, empty
    conversation. Calls for one user run one at a time under an
    advisory lock, so concurrent calls cannot leave two conversations
    flagged.
    """
    query = """
    MATCH (c:Conversation {{user_email: {user_email}, org_id: {org_id}}})
    WHERE c.is_current = true OR c.id = {id}
    SET c.is_current = (c.id = {id})
    RETURN c.id AS id
    """
    params = {
        'user_email': user_email,
        'org_id': org_id,
        'id': conversation_id or '',
    }
    await db.locked(
        f'current-conversation:{user_email}:{org_id}',
        lambda execute: execute(query, params, ['id']),
    )

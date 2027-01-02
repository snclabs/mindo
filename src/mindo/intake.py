"""Taking in what is written in the messengers: every message, and each only once."""

import hashlib
import logging
import unicodedata
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg

from mindo import approvals, messages
from mindo.config import Config
from mindo.config.model import Person
from mindo.messengers import Adapter, Busy, Incoming, NotDone, Refused, outbox
from mindo.redact import Redactor
from mindo.store import Store, storable
from mindo.tasks import UNFINISHED

_LOG = logging.getLogger(__name__)
LONGEST_BODY = 40_000
# Clocks differ, and a message can come into view a little after it was written.
_OVERLAP = timedelta(minutes=10)


def ident_key(conversation: str, sender: str, sent_at: datetime, body: str) -> str:
    """What a message is known by where the messenger gives no ID: the same whether it was
    read through an API or from a screen."""
    seen = " ".join(unicodedata.normalize("NFKC", body).split())
    minute = sent_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M")
    parts = (conversation, sender, minute, seen)
    text = "".join(f"{len(part)}:{part}" for part in parts)
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


class Intake:
    """Gives every message that comes in its place in the database.

    What is decided about a message, that it was seen, and how far the conversation has been
    read are written together: a message whose handling is cut off comes again, and one that
    was dealt with does not count a second time.
    """

    def __init__(self, store: Store, redactor: Redactor, config: Config) -> None:
        self._store = store
        self._redactor = redactor
        self._config = config

    async def receive(self, messenger: str, adapter: Adapter | None, message: Incoming) -> None:
        """Take in one message."""
        async with self._store.transaction() as connection:
            await self._take(connection, messenger, message)

    async def catch_up(self, messenger: str, adapter: Adapter) -> None:
        """Take in what was written since the last time this was done to its end.

        Everything since then is read once more, not only what came after the last message:
        an event can get lost while everything looks well, and is found here.
        """
        begun = adapter.now()
        # Where it begins is written down before anything is read: should that fail, what is
        # written from here on is missed all the same.
        async with self._store.transaction() as connection:
            await connection.execute(
                "INSERT INTO cursors AS r (conversation_id, last_good_at, watched_from)"
                " SELECT id, %(now)s, %(now)s FROM conversations"
                " WHERE messenger = %(messenger)s AND watch AND kind <> 'dm'"
                " ON CONFLICT (conversation_id, thread_ref) DO UPDATE"
                " SET last_good_at = EXCLUDED.last_good_at, watched_from = EXCLUDED.watched_from"
                " WHERE r.last_good_at IS NULL",
                {"now": begun, "messenger": messenger},
            )
            await connection.execute(
                "INSERT INTO connections AS c (messenger, status, last_good_at)"
                " VALUES (%s, 'connected', %s) ON CONFLICT (messenger) DO UPDATE"
                " SET last_good_at = EXCLUDED.last_good_at WHERE c.last_good_at IS NULL",
                (messenger, begun),
            )
        everything = await self._find_direct(messenger, adapter)
        async with self._store.transaction() as connection:
            found = await connection.execute(
                # A conversation between a person and mindo that is new may have begun while
                # nobody looked: since everything was read last.
                "SELECT c.id, coalesce(c.external_id, c.screen_name),"
                " coalesce(r.last_good_at, m.last_good_at), r.watched_from"
                " FROM conversations c LEFT JOIN connections m USING (messenger)"
                " LEFT JOIN cursors r ON r.conversation_id = c.id AND r.thread_ref = ''"
                " WHERE c.messenger = %s AND c.watch ORDER BY c.id",
                (messenger,),
            )
            watched = await found.fetchall()
        for number, conversation, last_good, watched_from in watched:
            since = min(last_good, begun) - _OVERLAP
            if watched_from is not None:
                since = max(since, min(watched_from, begun))
            if not await self._fetch(messenger, adapter, number, conversation, since, begun):
                everything = False
                continue
            async with self._store.transaction() as connection:
                await connection.execute(
                    "INSERT INTO cursors (conversation_id, last_good_at) VALUES (%s, %s)"
                    " ON CONFLICT (conversation_id, thread_ref)"
                    " DO UPDATE SET last_good_at = EXCLUDED.last_good_at",
                    (number, begun),
                )
        # What could not be read may hold a conversation that is new: the next time it is
        # looked for from where everything was read.
        async with self._store.transaction() as connection:
            if everything:
                await connection.execute(
                    "UPDATE connections SET last_good_at = %s WHERE messenger = %s",
                    (begun, messenger),
                )

    async def _find_direct(self, messenger: str, adapter: Adapter) -> bool:
        """Note the conversations that registered people have with mindo alone. Gives
        whether they could be asked for."""
        users = [person.ids[messenger] for person in self._config.people if messenger in person.ids]
        try:
            direct = await adapter.direct_conversations(sorted(users))
        except Refused as error:
            await self._unreadable(messenger, "direct messages", error)
            return False
        for person in self._config.people:
            # An approver is asked there, also one who has never written to mindo.
            user = person.ids.get(messenger)
            if user is None or "approver" not in person.roles or user in direct:
                continue
            try:
                direct[user] = await adapter.open_direct(user)
            except (Refused, NotDone, Busy) as error:
                _LOG.warning("approver %s cannot be asked alone: %s", person.name, error)
        async with self._store.transaction() as connection:
            # Somebody may be known by another ID now: what is for them is not for whoever
            # has the old one.
            await connection.execute(
                "UPDATE conversations SET person = NULL WHERE messenger = %s AND kind = 'dm'"
                " AND NOT external_id = ANY(%s)",
                (messenger, list(direct.values())),
            )
            for user, conversation in direct.items():
                number, _ = await self._conversation(connection, messenger, conversation, "dm")
                one = self._config.person_at(messenger, user)
                if one is not None:
                    await self._is_with(connection, number, one)
        return True

    async def _is_with(
        self, connection: psycopg.AsyncConnection, number: int, person: Person
    ) -> None:
        await connection.execute(
            "UPDATE conversations SET person = %s WHERE id = %s AND person IS DISTINCT FROM %s",
            (person.name, number, person.name),
        )

    async def _unreadable(self, messenger: str, what: str, error: Refused) -> None:
        _LOG.error("%s of messenger %s cannot be read: %s", what, messenger, error)
        detail = {"reason": f"{what}: {error}"}
        await self._store.audit("unreachable", "mindo", messenger, detail)

    async def _fetch(
        self,
        messenger: str,
        adapter: Adapter,
        number: int,
        conversation: str,
        since: datetime,
        now: datetime,
    ) -> bool:
        """Take in what was written in a conversation and its threads since then. Gives
        whether the conversation could be read; what cannot be read holds up nothing else."""
        begun_after = now - timedelta(days=self._config.limits.thread_catchup_days)
        try:
            missed = list(await adapter.fetch_since(conversation, None, since))
            threads = set(await adapter.threads_with_replies(conversation, since, begun_after))
        except Refused as error:
            await self._unreadable(messenger, f"conversation {conversation}", error)
            return False
        async with self._store.transaction() as connection:
            found = await connection.execute(
                "SELECT thread_ref FROM tasks WHERE conversation_id = %s AND status = ANY(%s)"
                " AND thread_ref IS NOT NULL",
                (number, [str(one) for one in UNFINISHED]),
            )
            threads |= {str(thread) for (thread,) in await found.fetchall()}
        for thread in sorted(threads):
            try:
                missed += await adapter.fetch_since(conversation, thread, since)
            except Refused as error:  # the message it began with may have been removed
                _LOG.warning("thread %s in %s cannot be read: %s", thread, conversation, error)
        for message in sorted(missed, key=lambda one: one.sent_at):
            await self.receive(messenger, adapter, message)
        return True

    async def _conversation(
        self, connection: psycopg.AsyncConnection, messenger: str, name: str, kind: str
    ) -> tuple[int, bool]:
        """The number of a conversation, and whether it is watched. One that is not known is
        noted; of those only the ones between a person and mindo are watched."""
        listed = any(
            one.id == name
            for registered in self._config.messengers
            if registered.name == messenger
            for one in registered.conversations
        )
        # One between a person and mindo is watched unless the configuration has its own
        # word on it, also when it had one before.
        insert = (
            "INSERT INTO conversations AS c (messenger, external_id, kind, watch)"
            " VALUES (%s, %s, %s, %s) ON CONFLICT (messenger, external_id) DO "
        )
        if kind == "dm" and not listed:
            insert += "UPDATE SET kind = 'dm', watch = true WHERE NOT c.watch"
        else:
            insert += "NOTHING"
        await connection.execute(insert.encode(), (messenger, name, kind, kind == "dm"))
        found = await connection.execute(
            "SELECT id, watch FROM conversations WHERE messenger = %s AND external_id = %s",
            (messenger, name),
        )
        (number, watch) = await found.fetchone() or (0, False)
        return int(number), bool(watch)

    async def _take(
        self, connection: psycopg.AsyncConnection, messenger: str, message: Incoming
    ) -> None:
        person = self._config.person_at(messenger, message.sender)
        kind = "dm" if message.direct else "channel"
        number, watched = await self._conversation(
            connection, messenger, message.conversation, kind
        )
        if message.direct and person is not None:
            await self._is_with(connection, number, person)
        # Hidden before anything is made of it, and before it is shortened.
        body = storable(self._redactor.head(message.body, LONGEST_BODY + 1))
        new = await self._is_new(connection, number, message, person, body)
        await self._note_place(connection, number, message)
        if not new or message.by_machine:
            return
        if not watched:
            if message.mentions_mindo:
                await self._not_registered(connection, number, message)
            return
        if person is None:
            thread = message.thread or str(message.message)
            if await approvals.is_about_one(connection, number, thread, message.sent_at, body):
                text = messages.no_right_to_approve()
                await self._stranger(connection, number, message, text)
            elif message.mentions_mindo or message.direct:
                await self._stranger(connection, number, message, messages.no_right())
            return
        await self._keep(connection, number, message, person, body)

    async def _is_new(
        self,
        connection: psycopg.AsyncConnection,
        number: int,
        message: Incoming,
        person: Person | None,
        body: str,
    ) -> bool:
        """Whether this message was not seen before; from now on it is."""
        sender = person.name if person is not None else message.sender_name
        key = ident_key(message.conversation, sender, message.sent_at, body)
        # Two messages that look the same in every way are numbered. Whoever takes in
        # another one of them at this moment waits.
        await connection.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, %s))", (key, number)
        )
        found = await connection.execute(
            "INSERT INTO seen_keys (conversation_id, ident_key, ident_ordinal, via, external_id)"
            " SELECT %(number)s, %(key)s, coalesce(max(ident_ordinal) + 1, 0), 'api', %(id)s"
            " FROM seen_keys"
            " WHERE conversation_id = %(number)s AND ident_key = %(key)s"
            " ON CONFLICT (conversation_id, external_id) DO NOTHING RETURNING ident_ordinal",
            {"number": number, "key": key, "id": message.message},
        )
        return await found.fetchone() is not None

    async def _note_place(
        self, connection: psycopg.AsyncConnection, number: int, message: Incoming
    ) -> None:
        await connection.execute(
            "INSERT INTO cursors AS c (conversation_id, thread_ref, last_external_id,"
            " last_seen_at) VALUES (%s, %s, %s, %s) ON CONFLICT (conversation_id, thread_ref)"
            " DO UPDATE SET last_external_id = EXCLUDED.last_external_id,"
            " last_seen_at = EXCLUDED.last_seen_at"
            " WHERE c.last_seen_at IS NULL OR c.last_seen_at < EXCLUDED.last_seen_at",
            (number, message.thread or "", message.message, message.sent_at),
        )

    async def _not_registered(
        self, connection: psycopg.AsyncConnection, number: int, message: Incoming
    ) -> None:
        """Say that mindo does nothing here, and note who asked; not what."""
        thread = message.thread or message.message
        text = messages.not_registered()
        await outbox.put(connection, self._redactor, number, text, thread=thread)
        await self._store.audit_in(
            connection,
            "unregistered_conversation",
            message.sender,
            message.conversation,
            {"message": message.message},
        )

    async def _stranger(
        self, connection: psycopg.AsyncConnection, number: int, message: Incoming, text: str
    ) -> None:
        """Say that this person has no right to ask, and note who it was; not what."""
        thread = message.thread or message.message
        await outbox.put(connection, self._redactor, number, text, thread=thread)
        detail = {"message": message.message}
        await self._store.audit_in(
            connection, "no_right", message.sender, message.conversation, detail
        )

    async def _keep(
        self,
        connection: psycopg.AsyncConnection,
        number: int,
        message: Incoming,
        person: Person,
        body: str,
    ) -> int:
        """Keep the message for what comes next: finding out what it asks for."""
        if len(body) > LONGEST_BODY:
            body = body[:LONGEST_BODY]
            if message.mentions_mindo or message.direct:  # else it may not be meant for mindo
                text = messages.too_long(LONGEST_BODY)
                thread = message.thread or message.message
                await outbox.put(connection, self._redactor, number, text, thread=thread)
        kept = await self._store.message_in(
            connection,
            number,
            str(message.message),
            sender=person.name,
            sender_name=message.sender_name,
            sent_at=message.sent_at,
            body=body,
            quoted=message.quoted,
            thread=message.thread,
            # What is written to mindo alone is meant for it.
            mentions_mindo=message.mentions_mindo or message.direct,
        )
        for file in message.files:
            name: Any = storable(self._redactor.head(file.name, 300))
            await connection.execute(
                "INSERT INTO attachments (message_id, name, size, status, reference)"
                " VALUES (%s, %s, %s, 'waiting', %s)",
                (kept, name, file.size, storable(file.reference)),
            )
        return kept

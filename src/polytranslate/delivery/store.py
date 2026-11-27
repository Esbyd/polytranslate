"""PostgreSQL side of the delivery worker (ADR-0003, ADR-0009).

Job rows are read and finished in system scope. Everything about the translation, its source
and the destination groups is read and written in *tenant* scope, so RLS limits the worker to
the job owner's rows even if a job pointed at someone else's translation.

Every destination group of the owner receives every source (FR-015, FR-037); a per-source
choice of destinations is not part of version 1.0.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Final

from sqlalchemy import and_, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from polytranslate.db.engine import SessionFactory, Tenant, system_scope, tenant_scope
from polytranslate.db.models import (
    BotStatus,
    Delivery,
    DeliveryStatus,
    DestinationGroup,
    ForumTopic,
    MediaStatus,
    Message,
    MessageMedia,
    SourceChat,
    Translation,
    TranslationStatus,
    UserSource,
    UserTargetLanguage,
)
from polytranslate.db.pipeline import OutboxRepository
from polytranslate.delivery.destinations import CheckResult
from polytranslate.delivery.render import SourceInfo
from polytranslate.delivery.worker import (
    DeliveryContext,
    DeliveryJobRef,
    DestinationRef,
    MediaRef,
    TopicRef,
)
from polytranslate.domain.media import MediaKind
from polytranslate.jobs.rows import OutboxJobRows

_FINISHED = (DeliveryStatus.SENT, DeliveryStatus.FAILED, DeliveryStatus.SKIPPED)
_COUNTED = frozenset({DeliveryStatus.SENT, DeliveryStatus.RETRYING, DeliveryStatus.FAILED})
_MEDIA_WAIT_S: Final = 5.0  # a file of this delivery is not downloaded yet
_ALBUM_SETTLE_S: Final = 3.0  # Telegram sends album items as separate, near-simultaneous messages


class DbDeliveryStore(OutboxJobRows):
    def __init__(self, factory: SessionFactory) -> None:
        super().__init__(factory)

    # ------------------------------------------------------------------ jobs (system scope)
    async def load_job(self, job_id: int) -> DeliveryJobRef | None:
        async with system_scope(self._factory) as scope:
            job = await OutboxRepository(scope).get(job_id)
            if job is None:
                return None
            value = job.payload.get("translation_id") if isinstance(job.payload, dict) else None
            valid = isinstance(value, int) and not isinstance(value, bool)
            return DeliveryJobRef(
                job_id=job.id,
                kind=job.kind,
                status=job.status,
                attempts=job.attempts,
                user_id=job.user_id,
                translation_id=value if valid else None,
            )

    # ------------------------------------------------------------------ tenant data
    async def load_context(self, user_id: int, translation_id: int) -> DeliveryContext | None:
        async with tenant_scope(self._factory, user_id) as tenant:
            s = tenant.session
            row = (
                await s.execute(
                    select(Translation, Message, SourceChat)
                    .join(
                        Message,
                        (Message.user_id == Translation.user_id)
                        & (Message.id == Translation.message_id),
                    )
                    .join(
                        UserSource,
                        (UserSource.user_id == Message.user_id)
                        & (UserSource.id == Message.user_source_id),
                    )
                    .join(SourceChat, SourceChat.id == UserSource.source_chat_id)
                    .where(Translation.id == translation_id, Translation.user_id == user_id)
                )
            ).first()
            if row is None:
                return None
            translation, message, chat = row
            if not _deliverable(translation, message):
                return None  # nothing to deliver for a skipped or failed language
            destinations = await _destinations(tenant, translation, message)
            media, album_member, media_wait_s = await _media(tenant, translation, message)
            return DeliveryContext(
                user_id=user_id,
                translation_id=translation.id,
                user_source_id=message.user_source_id,
                lang=translation.target_lang,
                text=translation.text,
                is_deleted=message.is_deleted,
                is_correction=message.version > 1,
                has_media=message.has_media,
                tg_message_id=message.tg_message_id,
                source=SourceInfo(
                    tg_chat_id=chat.tg_chat_id,
                    kind=chat.kind,
                    title=chat.title,
                    username=chat.username,
                    is_protected=chat.is_protected,
                ),
                destinations=destinations,
                media=media,
                album_member=album_member,
                media_wait_s=media_wait_s,
            )

    async def save_check(self, user_id: int, destination_id: int, result: CheckResult) -> None:
        values: dict[str, object] = {
            "bot_status": result.bot_status,
            "is_forum": result.is_forum,
            "can_manage_topics": result.can_manage_topics,
            "validated_at": func.now(),
            "updated_at": func.now(),
        }
        if result.title is not None:
            values["title"] = result.title
        async with tenant_scope(self._factory, user_id) as tenant:
            await tenant.session.execute(
                update(DestinationGroup)
                .where(DestinationGroup.id == destination_id, DestinationGroup.user_id == user_id)
                .values(**values)
                .execution_options(synchronize_session=False)
            )

    async def update_destination(
        self,
        user_id: int,
        destination_id: int,
        *,
        bot_status: BotStatus | None = None,
        is_forum: bool | None = None,
        can_manage_topics: bool | None = None,
        tg_chat_id: int | None = None,
    ) -> bool:
        values: dict[str, object] = {"updated_at": func.now()}
        if bot_status is not None:
            values["bot_status"] = bot_status
        if is_forum is not None:
            values["is_forum"] = is_forum
        if can_manage_topics is not None:
            values["can_manage_topics"] = can_manage_topics
        if tg_chat_id is not None:
            values["tg_chat_id"] = tg_chat_id
        async with tenant_scope(self._factory, user_id) as tenant:
            s = tenant.session
            if tg_chat_id is not None:
                taken = await s.scalar(
                    select(DestinationGroup.id).where(
                        DestinationGroup.user_id == user_id,
                        DestinationGroup.tg_chat_id == tg_chat_id,
                        DestinationGroup.id != destination_id,
                    )
                )
                if taken is not None:
                    return False  # the new group is already registered on its own
            result = await s.execute(
                update(DestinationGroup)
                .where(DestinationGroup.id == destination_id, DestinationGroup.user_id == user_id)
                .values(**values)
                .execution_options(synchronize_session=False)
            )
            return int(getattr(result, "rowcount", 0) or 0) == 1

    async def save_topic(
        self,
        user_id: int,
        destination_id: int,
        user_source_id: int,
        *,
        tg_topic_id: int,
        name: str,
        replaces: int | None,
    ) -> int:
        where = (
            (ForumTopic.user_id == user_id)
            & (ForumTopic.destination_id == destination_id)
            & (ForumTopic.user_source_id == user_source_id)
        )
        async with tenant_scope(self._factory, user_id) as tenant:
            s = tenant.session
            if replaces is not None:  # the old topic was deleted in the group
                replaced = await s.scalar(
                    update(ForumTopic)
                    .where(where, ForumTopic.tg_topic_id == replaces)
                    .values(tg_topic_id=tg_topic_id, name=name, updated_at=func.now())
                    .returning(ForumTopic.tg_topic_id)
                )
                if replaced is not None:
                    return int(replaced)
            inserted = await s.scalar(
                pg_insert(ForumTopic)
                .values(
                    user_id=user_id,
                    destination_id=destination_id,
                    user_source_id=user_source_id,
                    tg_topic_id=tg_topic_id,
                    name=name,
                )
                .on_conflict_do_nothing(index_elements=["destination_id", "user_source_id"])
                .returning(ForumTopic.tg_topic_id)
            )
            if inserted is not None:
                return int(inserted)
            current = await s.scalar(select(ForumTopic.tg_topic_id).where(where))
            return int(current) if current is not None else tg_topic_id

    async def save_topic_name(
        self, user_id: int, destination_id: int, user_source_id: int, name: str
    ) -> None:
        async with tenant_scope(self._factory, user_id) as tenant:
            await tenant.session.execute(
                update(ForumTopic)
                .where(
                    ForumTopic.user_id == user_id,
                    ForumTopic.destination_id == destination_id,
                    ForumTopic.user_source_id == user_source_id,
                )
                .values(name=name, updated_at=func.now())
                .execution_options(synchronize_session=False)
            )

    async def save_part(
        self,
        user_id: int,
        translation_id: int,
        destination_id: int,
        part_no: int,
        *,
        status: DeliveryStatus,
        tg_message_id: int | None = None,
        tg_topic_id: int | None = None,
        error_code: str | None = None,
    ) -> None:
        """Insert or update one part; a ``sent`` part is final and never overwritten."""
        counted = 1 if status in _COUNTED else 0
        sent_at = func.now() if status is DeliveryStatus.SENT else None
        values = {
            "status": status,
            "tg_message_id": tg_message_id,
            "tg_topic_id": tg_topic_id,
            "last_error_code": error_code[:64] if error_code else None,
            "sent_at": sent_at,
        }
        stmt = pg_insert(Delivery).values(
            user_id=user_id,
            translation_id=translation_id,
            destination_id=destination_id,
            part_no=part_no,
            attempts=counted,
            **values,
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=["translation_id", "destination_id", "part_no"],
            set_={**values, "attempts": Delivery.attempts + counted, "updated_at": func.now()},
            where=Delivery.status != DeliveryStatus.SENT,
        )
        async with tenant_scope(self._factory, user_id) as tenant:
            await tenant.session.execute(stmt)


def _deliverable(translation: Translation, message: Message) -> bool:
    """A finished translation; its text may be empty for a media-only message (Phase 8)."""
    return translation.status is TranslationStatus.DONE and (
        translation.text is not None or message.has_media
    )


async def _media(
    tenant: Tenant, translation: Translation, message: Message
) -> tuple[tuple[MediaRef, ...], bool, float]:
    """The media this delivery reposts, whether it is a non-leading album message, and how long
    to wait before sending.

    Media goes out once per group, not once per language: the user's first target language
    carries it, the other languages send text only. An album (messages sharing ``grouped_id``)
    is reposted as one media group by the delivery of its first message; corrections of edited
    messages never repost media (DEC-01).
    """
    if not message.has_media or message.version > 1:
        return (), False, 0.0
    s, uid = tenant.session, tenant.user_id
    first_lang = await s.scalar(
        select(UserTargetLanguage.lang)
        .where(UserTargetLanguage.user_id == uid)
        .order_by(UserTargetLanguage.position)
        .limit(1)
    )
    if translation.target_lang != first_lang:
        return (), False, 0.0
    if message.grouped_id is None:
        scope = Message.id == message.id
    else:
        scope = and_(
            Message.user_source_id == message.user_source_id,
            Message.grouped_id == message.grouped_id,
            Message.version == 1,
            Message.is_deleted.is_(False),
        )
    rows = (
        await s.execute(
            select(
                MessageMedia,
                Message.tg_message_id,
                func.extract("epoch", func.now() - Message.created_at),
            )
            .join(
                Message,
                and_(
                    Message.user_id == MessageMedia.user_id, Message.id == MessageMedia.message_id
                ),
            )
            .where(MessageMedia.user_id == uid, scope)
            .order_by(Message.tg_message_id, MessageMedia.id)
        )
    ).all()
    if not rows:
        return (), False, 0.0
    if rows[0][1] != message.tg_message_id:
        return (), True, 0.0  # the first album message carries the whole album
    items = tuple(
        MediaRef(
            media_id=media.id,
            tg_message_id=int(tg_message_id),
            kind=MediaKind(media.kind),
            status=media.status,
            storage_path=media.storage_path,
            size_bytes=media.size_bytes,
            file_name=media.file_name,
            error_code=media.error_code,
        )
        for media, tg_message_id, _age in rows
    )
    wait = 0.0
    if any(item.status is MediaStatus.PENDING for item in items):
        wait = _MEDIA_WAIT_S
    elif message.grouped_id is not None and float(rows[0][2]) < _ALBUM_SETTLE_S:
        wait = _ALBUM_SETTLE_S  # later album items may still be on their way
    return items, False, wait


async def _destinations(
    tenant: Tenant, translation: Translation, message: Message
) -> tuple[DestinationRef, ...]:
    s, uid = tenant.session, tenant.user_id
    groups = (
        await s.scalars(
            select(DestinationGroup)
            .where(DestinationGroup.user_id == uid)
            .order_by(DestinationGroup.id)
        )
    ).all()
    if not groups:
        return ()
    topics = {
        row.destination_id: TopicRef(row.tg_topic_id, row.name)
        for row in await s.scalars(
            select(ForumTopic).where(
                ForumTopic.user_id == uid, ForumTopic.user_source_id == message.user_source_id
            )
        )
    }
    finished: dict[int, set[int]] = defaultdict(set)
    for destination_id, part_no in await s.execute(
        select(Delivery.destination_id, Delivery.part_no).where(
            Delivery.user_id == uid,
            Delivery.translation_id == translation.id,
            Delivery.status.in_(_FINISHED),
        )
    ):
        finished[destination_id].add(part_no)
    replies = await _previous_versions(tenant, translation, message)
    return tuple(
        DestinationRef(
            destination_id=group.id,
            tg_chat_id=group.tg_chat_id,
            bot_status=group.bot_status,
            is_forum=group.is_forum,
            can_manage_topics=group.can_manage_topics,
            topic=topics.get(group.id),
            finished_parts=frozenset(finished.get(group.id, ())),
            reply_to=replies.get(group.id),
        )
        for group in groups
    )


async def _previous_versions(
    tenant: Tenant, translation: Translation, message: Message
) -> dict[int, int]:
    """DEC-01: per destination, the first delivered part of the latest earlier version."""
    if message.version <= 1:
        return {}
    rows = await tenant.session.execute(
        select(Delivery.destination_id, Delivery.tg_message_id)
        .join(
            Translation,
            (Translation.user_id == Delivery.user_id) & (Translation.id == Delivery.translation_id),
        )
        .join(
            Message,
            (Message.user_id == Translation.user_id) & (Message.id == Translation.message_id),
        )
        .where(
            Delivery.user_id == tenant.user_id,
            Delivery.part_no == 1,
            Delivery.status == DeliveryStatus.SENT,
            Delivery.tg_message_id.is_not(None),
            Translation.target_lang == translation.target_lang,
            Message.user_source_id == message.user_source_id,
            Message.tg_message_id == message.tg_message_id,
            Message.version < message.version,
        )
        .order_by(Message.version.desc(), Delivery.id.desc())
    )
    replies: dict[int, int] = {}
    for destination_id, tg_message_id in rows:
        if tg_message_id is not None:
            replies.setdefault(destination_id, tg_message_id)
    return replies

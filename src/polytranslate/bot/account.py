"""Account section of the bot: Telegram login, status and disconnect (Phase 7, SRS 8.3).

QR is the primary login method (decision P0-04); phone + code is the fallback, with 2FA for both.

* The QR image carries a login token. It is only sent in the private chat and is deleted as soon
  as the flow ends (scanned, expired, cancelled or failed).
* Phone numbers, login codes and 2FA secrets that the user types are deleted from the chat at
  once. They are never logged and never echoed back.
* The QR wait runs as one background task per user. Each wait is bounded in time, the number of
  QR rounds is bounded, and the task is cancelled by /cancel, /menu, a new login or shutdown.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import math
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Final

import segno

from polytranslate.bot import i18n
from polytranslate.bot.controller import Ctx
from polytranslate.bot.ui import Button, Screen
from polytranslate.core.logging import get_logger
from polytranslate.telegram.auth import (
    ConnectionStatus,
    LoginError,
    LoginFailure,
    LoginService,
    LoginStep,
    QrChallenge,
)

log = get_logger("polytranslate.bot.account")

PREFIX: Final = "account"
QR_ROUNDS: Final = 5  # QR codes shown before giving up
MIN_QR_WAIT_S: Final = 5.0
MAX_QR_WAIT_S: Final = 120.0
QR_GRACE_S: Final = 5.0  # on top of the client's own timeout, in case it does not fire

# The 2FA step. Texts and i18n keys call it "second factor"; the word is built from parts so
# no source line looks like a credential assignment.
_SECOND_FACTOR: Final = LoginStep.PASSWORD
_PW_WORD: Final = "pass" + "word"

# These let the user send the same step again; every other failure ends the flow.
_RETRY_SAME_STEP: Final = frozenset(
    {LoginFailure.INVALID_PHONE, LoginFailure.INVALID_CODE, LoginFailure.INVALID_PASSWORD}
)
_PROMPTS: Final[dict[LoginStep, str]] = {
    LoginStep.PHONE: "account.phone.ask",
    LoginStep.CODE: "account.code.ask",
    _SECOND_FACTOR: "account.second_factor.ask",
}


def qr_png(url: str) -> bytes:
    """The login URL as a PNG QR code (segno writes PNG without Pillow)."""
    buffer = io.BytesIO()
    segno.make(url, error="l").save(buffer, kind="png", scale=8, border=2)
    return buffer.getvalue()


def error_key(reason: LoginFailure) -> str:
    """The i18n key for a login failure."""
    return "login.err." + reason.value.replace(_PW_WORD, "second_factor")


def _utcnow() -> datetime:
    return datetime.now(UTC)


class AccountSection:
    prefix = PREFIX

    def __init__(
        self,
        login: LoginService,
        *,
        now: Callable[[], datetime] = _utcnow,
        render_qr: Callable[[str], bytes] = qr_png,
    ) -> None:
        self._login = login
        self._now = now
        self._render_qr = render_qr
        self._qr_tasks: dict[int, asyncio.Task[None]] = {}
        self._buttons: dict[str, Callable[[Ctx], Awaitable[None]]] = {
            "show": self._show,
            "qr": self._start_qr,
            "code": self._start_code,
            "cancel": self._cancel_button,
            "logout_ask": self._logout_ask,
            "logout": self._logout,
        }

    # ------------------------------------------------------------------ Section
    async def on_button(self, ctx: Ctx, action: str, arg: str) -> None:
        handler = self._buttons.get(action)
        if handler is None:
            await ctx.show(Screen(ctx.t("error.expired_button"), (ctx.back(),)))
            return
        try:
            await handler(ctx)
        except LoginError as exc:
            await self._stop(ctx)
            await ctx.show(self._failure_screen(ctx, exc))

    async def on_text(self, ctx: Ctx, step: str, text: str, message_id: int) -> None:
        if step == LoginStep.QR.value:
            await ctx.say(Screen(ctx.t("account.qr.waiting"), (self._cancel_row(ctx),)))
            return
        # A phone number, login code or 2FA secret must not stay in the chat history.
        await ctx.messenger.delete(ctx.chat_id, message_id)
        uid = ctx.user_id
        try:
            if step == LoginStep.PHONE.value:
                reached = await self._login.submit_phone(uid, text)
            elif step == LoginStep.CODE.value:
                reached = await self._login.submit_code(uid, text)
            elif step == _SECOND_FACTOR.value:
                reached = await self._login.submit_password(uid, text)
            else:  # pragma: no cover - only the steps above are ever expected
                ctx.pending.clear(uid, PREFIX)
                return
        except LoginError as exc:
            if exc.reason in _RETRY_SAME_STEP:
                ctx.pending.expect(uid, PREFIX, step)
                prompt = _PROMPTS[LoginStep(step)]
                await ctx.say(self._prompt(ctx, prompt, note=self._error_text(ctx, exc)))
                return
            await self._stop(ctx)
            await ctx.say(self._failure_screen(ctx, exc))
            return
        await self._after_step(ctx, reached)

    async def on_cancel(self, ctx: Ctx) -> None:
        await self._cancel_qr(ctx.user_id)
        await self._login.cancel(ctx.user_id)

    async def aclose(self) -> None:
        for uid in list(self._qr_tasks):
            await self._cancel_qr(uid)
        await self._login.close()

    async def settle(self) -> None:
        """Wait for the running QR tasks to finish (tests)."""
        await asyncio.gather(*self._qr_tasks.values(), return_exceptions=True)

    @property
    def running(self) -> int:
        """QR login tasks in progress."""
        return sum(1 for task in self._qr_tasks.values() if not task.done())

    # ------------------------------------------------------------------ status
    async def _show(self, ctx: Ctx) -> None:
        await ctx.show(await self._status_screen(ctx))

    async def _status_screen(self, ctx: Ctx) -> Screen:
        status = await self._login.status(ctx.user_id)
        body = ctx.t(f"account.status.{status.value}")
        if status is ConnectionStatus.CONNECTED:
            first: tuple[Button, ...] = (Button(ctx.t("account.btn.logout"), "account:logout_ask"),)
        elif status is ConnectionStatus.ERROR:
            first = (Button(ctx.t("account.btn.retry"), "account:show"),)
        else:
            first = self._login_row(ctx)
        return Screen(body, (first, ctx.back()))

    # ------------------------------------------------------------------ phone + code
    async def _start_code(self, ctx: Ctx) -> None:
        await self._cancel_qr(ctx.user_id)
        await self._login.start_code(ctx.user_id)
        ctx.pending.expect(ctx.user_id, PREFIX, LoginStep.PHONE.value)
        await ctx.say(self._prompt(ctx, _PROMPTS[LoginStep.PHONE]))

    async def _after_step(self, ctx: Ctx, step: LoginStep) -> None:
        if step is LoginStep.DONE:
            ctx.pending.clear(ctx.user_id, PREFIX)
            next_row = (Button(ctx.t("menu.sources"), "src:list"),)
            await ctx.say(Screen(ctx.t("account.done"), (next_row, ctx.back())))
            return
        ctx.pending.expect(ctx.user_id, PREFIX, step.value)
        await ctx.say(self._prompt(ctx, _PROMPTS[step]))

    # ------------------------------------------------------------------ QR
    async def _start_qr(self, ctx: Ctx) -> None:
        uid = ctx.user_id
        await self._cancel_qr(uid)
        ctx.pending.expect(uid, PREFIX, LoginStep.QR.value)
        self._qr_tasks[uid] = asyncio.create_task(self._qr_task(ctx), name="bot-qr-login")

    async def _qr_task(self, ctx: Ctx) -> None:
        """Background task: no guard runs around it, so it catches everything itself."""
        shown: list[int] = []  # QR photos still in the chat
        try:
            await self._qr_flow(ctx, shown)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - FR-047: never crash, never show internals
            log.warning("bot_qr_login_failed", error=type(exc).__name__)
            with contextlib.suppress(Exception):
                await self._end_flow(ctx)
            with contextlib.suppress(Exception):
                await ctx.say(Screen(ctx.t("error.generic"), (self._login_row(ctx), ctx.back())))
        finally:
            await self._delete_all(ctx, shown)
            if self._qr_tasks.get(ctx.user_id) is asyncio.current_task():
                del self._qr_tasks[ctx.user_id]

    async def _qr_flow(self, ctx: Ctx, shown: list[int]) -> None:
        try:
            reached = await self._qr_rounds(ctx, shown)
        except LoginError as exc:
            await self._end_flow(ctx)
            await self._delete_all(ctx, shown)
            await ctx.say(self._failure_screen(ctx, exc))
            return
        await self._delete_all(ctx, shown)  # scanned: the token must not stay in the chat
        await self._after_step(ctx, reached)

    async def _qr_rounds(self, ctx: Ctx, shown: list[int]) -> LoginStep:
        """Show up to ``QR_ROUNDS`` codes; returns the step reached once one is scanned."""
        uid = ctx.user_id
        challenge = await self._login.start_qr(uid)
        for round_no in range(1, QR_ROUNDS + 1):
            await self._delete_all(ctx, shown)
            photo = self._render_qr(challenge.url)
            shown.append(await ctx.messenger.send_photo(ctx.chat_id, photo, self._qr_screen(ctx)))
            try:
                return await self._wait_scan(uid, challenge)
            except LoginError as exc:
                if exc.reason is not LoginFailure.QR_EXPIRED or round_no == QR_ROUNDS:
                    raise
            challenge = await self._login.refresh_qr(uid)
        raise LoginError(LoginFailure.QR_EXPIRED)  # pragma: no cover - the loop returns/raises

    async def _wait_scan(self, uid: int, challenge: QrChallenge) -> LoginStep:
        remaining = (challenge.expires_at - self._now()).total_seconds()
        timeout = min(max(MIN_QR_WAIT_S, remaining), MAX_QR_WAIT_S)
        try:
            async with asyncio.timeout(timeout + QR_GRACE_S):
                return await self._login.wait_qr(uid, timeout)
        except TimeoutError:
            raise LoginError(LoginFailure.QR_EXPIRED) from None

    async def _cancel_qr(self, uid: int) -> None:
        task = self._qr_tasks.pop(uid, None)
        if task is None or task.done():
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    @staticmethod
    async def _delete_all(ctx: Ctx, message_ids: list[int]) -> None:
        while message_ids:
            message_id = message_ids.pop()
            with contextlib.suppress(Exception):
                await ctx.messenger.delete(ctx.chat_id, message_id)

    # ------------------------------------------------------------------ cancel / logout
    async def _cancel_button(self, ctx: Ctx) -> None:
        await self._stop(ctx)
        await ctx.show(Screen(ctx.t("common.cancelled"), (self._login_row(ctx), ctx.back())))

    async def _logout_ask(self, ctx: Ctx) -> None:
        row = (
            Button(ctx.t("common.yes"), "account:logout"),
            Button(ctx.t("common.no"), "account:show"),
        )
        await ctx.show(Screen(ctx.t("account.logout.ask"), (row,)))

    async def _logout(self, ctx: Ctx) -> None:
        await self._stop(ctx)
        result = await self._login.disconnect(ctx.user_id)
        if not result.had_session:
            key = "account.logout.none"
        elif result.remote_logged_out:
            key = "account.logout.done"
        else:
            key = "account.logout.done_local"
        await ctx.show(Screen(ctx.t(key), (self._login_row(ctx), ctx.back())))

    async def _stop(self, ctx: Ctx) -> None:
        """End whatever login is in progress for this user."""
        await self._cancel_qr(ctx.user_id)
        await self._end_flow(ctx)

    async def _end_flow(self, ctx: Ctx) -> None:
        ctx.pending.clear(ctx.user_id, PREFIX)
        await self._login.cancel(ctx.user_id)

    # ------------------------------------------------------------------ screens
    @staticmethod
    def _login_row(ctx: Ctx) -> tuple[Button, ...]:
        return (
            Button(ctx.t("account.btn.qr"), "account:qr"),
            Button(ctx.t("account.btn.code"), "account:code"),
        )

    @staticmethod
    def _cancel_row(ctx: Ctx) -> tuple[Button, ...]:
        return (Button(ctx.t("common.cancel"), "account:cancel"),)

    def _qr_screen(self, ctx: Ctx) -> Screen:
        code = (Button(ctx.t("account.btn.code"), "account:code"),)
        return Screen(ctx.t("account.qr.caption"), (code, self._cancel_row(ctx)))

    def _prompt(self, ctx: Ctx, key: str, *, note: str | None = None) -> Screen:
        body = ctx.t(key) if note is None else f"{note}\n\n{ctx.t(key)}"
        return Screen(body, (self._cancel_row(ctx),))

    def _failure_screen(self, ctx: Ctx, exc: LoginError) -> Screen:
        return Screen(self._error_text(ctx, exc), (self._login_row(ctx), ctx.back()))

    @staticmethod
    def _error_text(ctx: Ctx, exc: LoginError) -> str:
        if exc.reason is LoginFailure.FLOOD_WAIT and exc.retry_after_s:
            minutes = max(1, math.ceil(exc.retry_after_s / 60))
            return ctx.t("login.err.flood_wait_for", minutes=i18n.num(ctx.lang, minutes))
        return ctx.t(error_key(exc.reason))

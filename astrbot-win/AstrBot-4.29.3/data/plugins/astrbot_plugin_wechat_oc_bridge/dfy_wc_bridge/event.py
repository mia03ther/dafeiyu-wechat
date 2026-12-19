"""事件层：io-wechat 消息 -> AstrBot 消息对象/事件，回复再落回 io-wechat。"""

from __future__ import annotations

import time

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain
from astrbot.api.message_components import At, Plain
from astrbot.api.platform import (
    AstrBotMessage,
    Group,
    MessageMember,
    MessageType,
)

from .chain import send_chain
from .io_client import IoWechatClient
from .adapter import PLATFORM

# Drop stale group replies (2026-12-11): the LLM pipeline takes ~25-60s
# per reply and events queue up behind it, so a reply can land minutes
# after the message it answers. In a fast group chat that reads as
# flooding ("slow replies catching up on old messages"). If the original
# message is older than this when the reply is ready, drop it instead of
# sending it. 180s leaves headroom for normal LLM latency (~35s) while
# cutting the backlog tail. Group only; DMs are 1:1 and a late reply is
# still wanted there.
STALE_REPLY_MAX_AGE_S = 180


class WechatAutoEvent(AstrMessageEvent):
    """把流水线的 event.send() 落成 io-wechat 的 /send。"""

    def __init__(self, message_str, message_obj, session_id, client: IoWechatClient):
        super().__init__(message_str, message_obj, PLATFORM, session_id)
        self._client = client

    async def send(self, message: MessageChain) -> None:
        await super().send(message)
        # Stale-reply drop: don't send a group reply whose original
        # message is already minutes old -- the conversation moved on and
        # the reply would only add to the flood. The original message's
        # Unix ts rides on raw_message (set in build_event).
        if str(self.session_id or "").endswith("@chatroom"):
            raw = getattr(self.message_obj, "raw_message", None) or {}
            ts = raw.get("ts")
            age = 0.0
            if ts:
                try:
                    age = time.time() - float(ts)
                except (TypeError, ValueError):
                    age = 0.0
            if age > STALE_REPLY_MAX_AGE_S:
                logger.warning(
                    f"[wechat_bridge] 丢弃过期群回复 {age:.0f}s "
                    f"{self.session_id}"
                )
                return
        await send_chain(self._client, self.session_id, message)


def build_event(item: dict, client: IoWechatClient, session_id: str, proactive: bool = False) -> WechatAutoEvent:
    chat = session_id
    chat_name = str(item.get("chat") or chat)
    sender_name = str(item.get("sender") or "").strip()
    sender_uid = str(item.get("sender_uid") or "").strip() or sender_name
    text = str(item.get("content") or "").strip()
    is_group = str(item.get("chat_type") or "") == "group"

    # 微信正文里的 “@机器人” 只是普通文本，AstrBot 的唤醒检查只认 At 消息段。
    # 这里按 io-wechat 给的 mentions 还原成 At，并把 @昵称 从正文里去掉，
    # 否则群里 @ 她不会唤醒，@ 完再接 “/听歌” 也会因为字符串开头不是指令而不匹配。
    bot_names = [
        str(m.get("name") or "")
        for m in (item.get("mentions") or [])
        if isinstance(m, dict) and m.get("is_bot") and str(m.get("name") or "")
    ]
    if not bot_names and is_group and "@大肥鱼" in text:
        # Fallback mention: io-wechat sometimes leaves `mentions` empty
        # even when the text literally @s the bot. The poller already
        # treats that as a mention and emits it, but without an At
        # segment AstrBot's wake check ignores the event and the @ is
        # silently never answered. Synthesize the mention here so the
        # At segment is created and the @name is stripped below.
        bot_names = ["大肥鱼"]
    for name in bot_names:
        text = text.replace(f"@{name}", "", 1)
    text = text.strip()

    obj = AstrBotMessage()
    obj.type = MessageType.GROUP_MESSAGE if is_group else MessageType.FRIEND_MESSAGE
    obj.self_id = "wechatauto"
    obj.session_id = chat
    obj.message_id = str(item.get("id") or item.get("seq") or int(time.time()))
    obj.group = Group(group_id=chat, group_name=chat_name) if is_group else None
    obj.sender = MessageMember(user_id=sender_uid, nickname=sender_name or sender_uid)
    # Proactive mode: when the poller decides the bot should chime in on
    # its own, add a synthetic At so AstrBot's wake check treats this group
    # message as addressing the bot and generates a reply.
    if proactive and not bot_names:
        bot_names = ["大肥鱼🐟"]
    obj.message = [At(qq=obj.self_id, name=name) for name in bot_names]
    obj.message.append(Plain(text))
    obj.message_str = text
    obj.raw_message = item
    return WechatAutoEvent(text, obj, chat, client)

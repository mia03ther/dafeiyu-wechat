"""插件入口：只做装配与生命周期，具体实现见 dfy_wc_bridge 包。

分层：
    settings  配置
    io_client io-wechat 的 /messages、/send
    chain     消息链拆解与发送落地
    adapter   平台注册（主动/分条发送）
    event     消息 -> AstrBot 事件
    poller    轮询、过滤、投递事件队列
"""

from __future__ import annotations

import os
import re
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.append(_HERE)

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import LLMResponse
from astrbot.api.star import Context, Star, register

from dfy_wc_bridge.poller import WechatPoller
from dfy_wc_bridge.settings import load_settings

# Hard cap for group chat replies: keep the bot to one short sentence.
# Qwen keeps ignoring the persona brevity rule in group context, so
# enforce it here. Cut at the first sentence end, at the first clause
# comma after 20 chars, or 150 chars.
_MAX_REPLY_CHARS = 150
# Minimum reply length before a clause comma may cut it. Below this a
# comma is part of a short opener ("行吧，那我先去…") and must not cut.
_CLAUSE_MIN_CHARS = 20
_SENT_END = ("。", "！", "？", "\n")
# MaiBot-style thinking-block stripping: the model sometimes leaks its
# chain-of-thought into the visible reply. Strip those blocks before
# anything else; a reply that is only thinking is replaced, never sent.
_THINK_TAG_RE = re.compile(
    r"<(think|thinking|analysis)>.*?</\1>", re.I | re.S)
_THINK_HEADING_RE = re.compile(
    r"(思考过程|思维链|Thinking Process|分析过程)[：:].*?(?=\n\S|\Z)",
    re.S)
_THINK_BRACKET_RE = re.compile(r"⌊.*?⌉", re.S)
# Fallback when the reply is empty after stripping, or absurdly long:
# MaiBot replaces an over-long ramble with a short default instead of
# truncating mid-thought, which reads more natural in a group chat.
_FALLBACK_REPLIES = ("喵～", "嗯嗯喵～", "知道啦喵～")
# Echo-back pattern: the model quotes the sender's own words back at
# them ("MIA_Ether，你那句'准备建设了'"). That is never a real reply;
# it happens because the user's recent messages sit in the context.
# Block it and fall back instead of sending the parroted line.
# NOTE: a quote char must follow the phrase, so a plain "你说的对"
# (you're right) is not blocked.
_ECHO_RE = re.compile(r"你那句['\"“‘]|你说的['\"“‘]|你刚才说['\"“‘]")
# Narrator pattern: the model describes what the user did instead of
# responding ("MIA_Ether 发了个链接，让大家用浏览器实际游玩").
# A reply that narrates the user's action is never useful.
_PARROT_RE = re.compile(r"发了个链接|发了一个链接|分享了个链接|分享了一个链接")
# Hallucinated "REACT 表情 N" suffix: the model invents a react action
# that does not exist ("REACT 表情 80", "REACT 表情 5(5)"). It is
# always a suffix, so strip it and everything after it; the text
# before it is usually a fine reply.
# Model also invents other mood words ("REACT 悠闲(29)", "REACT 开心"),
# so match REACT + an optional short mood word + optional numbers, at end.
_REACT_RE = re.compile(
    r"\s*react\b\s*(?:[\u4e00-\u9fff]{1,4}|[A-Za-z]{1,10})?\s*\d*\s*(\(\d+\))?\s*$",
    re.IGNORECASE,
)


@register(
    "astrbot_plugin_wechat_oc_bridge",
    "dafeiyu-local",
    "微信小号桥接：io-wechat 收发接入 AstrBot",
    "v1.0.0",
)
class WechatBridge(Star):
    def __init__(self, context: Context):
        super().__init__(context)
        settings = load_settings(_HERE)
        self._poller = WechatPoller(context, settings) if settings.get("enabled", True) else None

    async def initialize(self) -> None:
        if self._poller is None:
            logger.info("[wechat_bridge] 已在 config.json 中禁用")
            return
        await self._poller.start()

    async def terminate(self) -> None:
        if self._poller is not None:
            await self._poller.stop()

    @filter.on_llm_response()
    async def _truncate_group_reply(
        self, event: AstrMessageEvent, response: LLMResponse
    ) -> None:
        """Enforce one short sentence for WeChat group replies.

        The model keeps writing long analytical replies in group context
        despite the persona brevity rule. First strip any leaked thinking
        blocks (MaiBot-style); a reply that is only thinking is replaced
        with a short default. Then cut the reply to its first sentence,
        its first clause comma after 20 chars, or 150 chars, so the bot
        stays terse. The comma cut matters because the model packs its
        analysis into one run-on sentence with commas and no sentence
        end until the very last character.
        """
        umo = event.unified_msg_origin or ""
        if not umo.startswith("wechatauto:"):
            return
        text = (response.completion_text or "").strip()
        # Strip leaked chain-of-thought before anything else.
        text = _THINK_TAG_RE.sub("", text)
        text = _THINK_BRACKET_RE.sub("", text)
        text = _THINK_HEADING_RE.sub("", text).strip()
        # Strip a hallucinated "REACT 表情 N" suffix (see _REACT_RE).
        text = _REACT_RE.sub("", text).strip()
        if not text or _ECHO_RE.search(text) or _PARROT_RE.search(text):
            # Empty after stripping, parroting the sender's own words,
            # or narrating what the user did ("X 发了个链接"). Never send it.
            response.completion_text = _FALLBACK_REPLIES[0]
            return
        # Find the earliest cut: first sentence end, or first clause comma
        # after _CLAUSE_MIN_CHARS. Hard cap at _MAX_REPLY_CHARS.
        cut = _MAX_REPLY_CHARS
        for i, ch in enumerate(text[:_MAX_REPLY_CHARS]):
            if ch in _SENT_END:
                cut = i + 1
                break
            if ch == "，" and i >= _CLAUSE_MIN_CHARS:
                cut = i
                break
        if cut >= len(text):
            response.completion_text = text
        elif cut >= _MAX_REPLY_CHARS:
            response.completion_text = text[:_MAX_REPLY_CHARS].rstrip() + "…"
        else:
            response.completion_text = text[:cut].rstrip()

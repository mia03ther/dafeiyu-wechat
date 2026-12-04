"""消息链拆解：只取正文，落成 io-wechat 的 /send。

微信侧只保留文字收发；@、引用、图片/文件/语音都需要额外窗口点击或转文件发送，
已从 io-wechat 移除，这里也一并忽略。

MaiBot P1-3（2026-11-17）：群聊回复按句切成 2–3 段分开发，像真人打字，
第 2 段起带打字延迟（0.2s/汉字，单段封顶 4s）。私聊不拆。kill switch：
C:/dafeiyu-open/split_disabled 存在即不拆。
"""

from __future__ import annotations

import asyncio
import os
import re

from astrbot.api.event import MessageChain
from astrbot.api.message_components import Plain

from .io_client import IoWechatClient

SPLIT_FLAG = r"C:\dafeiyu-open\split_disabled"
MAX_SEGMENTS = 3

# Safety net: the on_llm_response hook in main.py strips these, but
# proactive replies bypass that hook (2026-12-03 14:50: a proactive
# reply carried "REACT 表情80(80)" with no prompt_audit entry, so the
# hook never saw it). Clean here so nothing leaky ever reaches WeChat,
# whichever path generated the reply. Mirrors the patterns in main.py.
# Model also invents other mood words ("REACT 悠闲(29)", "REACT 开心"),
# so match REACT + an optional short mood word + optional numbers, at end.
_REACT_RE = re.compile(
    r"\s*react\b\s*(?:[\u4e00-\u9fff]{1,4}|[A-Za-z]{1,10})?\s*\d*\s*(\(\d+\))?\s*$",
    re.IGNORECASE,
)
_THINK_TAG_RE = re.compile(r"<(think|thinking|analysis)>.*?</\1>", re.I | re.S)
_THINK_BRACKET_RE = re.compile(r"⌊.*?⌉", re.S)
_THINK_HEADING_RE = re.compile(
    r"(思考过程|思维链|Thinking Process|分析过程)[：:].*?(?=\n\S|\Z)", re.S)


def _split_segments(text: str) -> list[str]:
    """Split a reply into <=3 sentence segments (MaiBot-style).

    Split on ，,。;！？ and newlines, never inside quotes; merge short or
    identical neighbours so we don't spam one-character segments.
    """
    text = (text or "").strip()
    if not text:
        return []
    parts = re.split(r"(?<=[，。；！？\n])", text)
    segs = [p.strip() for p in parts if p.strip()]
    if len(segs) <= 1:
        return segs
    merged: list[str] = []
    for s in segs:
        if merged and (len(s) <= 2 or s == merged[-1]):
            merged[-1] = merged[-1] + s
        else:
            merged.append(s)
    # If still over the cap, merge the shortest neighbours until it fits.
    while len(merged) > MAX_SEGMENTS:
        i = min(range(len(merged) - 1),
                key=lambda k: len(merged[k]) + len(merged[k + 1]))
        merged[i:i + 2] = [merged[i] + merged[i + 1]]
    return merged


def _typing_delay_s(segment: str) -> float:
    """0.2s per CJK char, 0.1s per other char, cap 4s (MaiBot P1-3)."""
    n_cjk = sum(1 for ch in segment if "\u4e00" <= ch <= "\u9fff")
    n_other = max(0, len(segment) - n_cjk)
    return min(4.0, 0.2 * n_cjk + 0.1 * n_other)


def chain_text(chain: MessageChain) -> str:
    """只取正文。At 不算正文：微信没有 At 消息段，塞进正文只会变成一串 "@wxid"。"""
    parts: list[str] = []
    for seg in chain.chain:
        if isinstance(seg, Plain) and seg.text:
            parts.append(seg.text)
    return "".join(parts).strip()


async def send_chain(
    client: IoWechatClient,
    session_id: str,
    message: MessageChain,
) -> None:
    """把一条 AstrBot 消息链落成 io-wechat 的 /send（仅文字）。

    群聊：长回复切成 2–3 段分开发（第 2 段起带打字延迟）；私聊和 kill
    switch 时保持原来的一次性发送。
    """
    text = chain_text(message)
    # Last-resort cleaning (see module comment): strip leaked thinking
    # and a hallucinated "REACT 表情 N" suffix before anything is sent.
    text = _THINK_TAG_RE.sub("", text)
    text = _THINK_BRACKET_RE.sub("", text)
    text = _THINK_HEADING_RE.sub("", text)
    text = _REACT_RE.sub("", text).strip()
    # Drop a trailing dangling comma: the model often trails off with
    # "…嘛，" and a reply ending in "，" reads as an unfinished sentence.
    # Proactive replies bypass the hook's truncation, so this is the only
    # place that can catch it for every outgoing reply.
    text = text.rstrip("，、").strip()
    if not text:
        # Only thinking / only a hallucinated suffix: send nothing.
        return
    is_group = str(session_id or "").endswith("@chatroom")
    if not is_group or os.path.exists(SPLIT_FLAG):
        await client.send_text(session_id, text)
        return
    segments = _split_segments(text)
    if len(segments) <= 1:
        await client.send_text(session_id, text)
        return
    for idx, seg in enumerate(segments):
        if idx > 0:
            await asyncio.sleep(_typing_delay_s(seg))
        ok = await client.send_text(session_id, seg)
        if not ok:
            # One segment failed: send the rest (incl. the failed one)
            # joined as a single message so nothing is lost.
            rest = "".join(segments[idx:])
            await client.send_text(session_id, rest)
            return

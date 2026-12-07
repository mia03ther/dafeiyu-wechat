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

import asyncio
import os
import re
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.append(_HERE)

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import LLMResponse, ProviderRequest
from astrbot.api.star import Context, Star, register

from dfy_wc_bridge.poller import WechatPoller
from dfy_wc_bridge.settings import load_settings

# Hard cap for group chat replies: keep the bot to one short sentence.
# Qwen keeps ignoring the persona brevity rule in group context, so
# enforce it here. Cut at the first sentence end, or 150 chars.
# NOTE (2026-12-07): there used to be a third cut -- the first clause
# comma after 20 chars -- to stop the model packing analysis into one
# run-on sentence. Removed: in Chinese a comma often separates a setup
# clause from its payoff ("B费这种爱自由发挥的到他手上，就废了"),
# so cutting at the comma left a dangling half-thought with the
# conclusion chopped off. A 150-char cap with "…" is the honest
# fallback for a run-on sentence instead.
_MAX_REPLY_CHARS = 150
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
# Planner paraphrase wall (MaiBot chat_anlyze, 2026-12-04): before the
# reply model sees the message, a short Planner call paraphrases the
# situation in its own words (100-200 chars, NO verbatim quotes). The
# paraphrase is appended to this call's system_prompt only, never to the
# message content, so it never enters conversation history (injected
# message content gets echoed back -- see the 2026-12-02 persona-card
# incident). The reply model then answers from the paraphrase instead
# of echoing the raw message. Kill switch: planner_disabled flag file
# in C:\dafeiyu-open (presence = OFF, no restart).
_PLANNER_FLAG = r"C:\dafeiyu-open\planner_disabled"
_PLANNER_SYSTEM = (
    "你是群聊的观察员。用一段话，约100-200字，描述当前对话局面："
    "梳理上文核心逻辑，提炼关键事实结论。"
    "不要原文引用，不要复制任何人的原话；"
    "不要评价回复价值，不要写回复原因，不要指导如何回复。"
    "先输出这段转述，然后单独一行写力度：【力度：简短】或【力度：正常】。"
    "简短=日常闲聊，随口接一句；正常=对方在提问或需要一个明确回答。"
    "如果对话中出现群友可能不懂的高级/专业名词（技术术语、黑话、"
    "缩写等），再单独一行写：【科普：名词=一句话通俗解释】。"
    "只科普真正高级的词，日常词、常见词不要科普；没有需要科普的词"
    "就不写这一行。"
)
# Tier instruction, appended to the Planner's user prompt as well as the
# system prompt: DeepSeek-flash ignored it when it lived only in the
# system prompt (tier test 2026-12-04: 0/4 scenarios marked a tier).
# Tier instruction, appended to the Planner's user prompt as well as the
# system prompt: DeepSeek-flash ignored it when it lived only in the
# system prompt (tier test 2026-12-04: 0/4 scenarios marked a tier).
_PLANNER_PROMPT_SUFFIX = (
    "\n\n转述后单独一行写力度：【力度：简短】或【力度：正常】。"
    "如有群友可能不懂的高级名词，再单独一行写【科普：名词=一句话通俗解释】。"
)
# Reply tiers (MaiBot reply_style, 2026-12-04): the Planner picks the
# tier and the hook appends the matching guidance. Only two tiers:
# the user's one-sentence rule (enforced by the truncation hook) caps
# length, so a "long" tier would be cut to one sentence anyway -- it is
# deliberately omitted until the user relaxes the brevity rule.
_TIER_GUIDANCE = {
    "简短": "【回复力度：简短】随口接一句就行，1-2句日常口语。",
    "正常": "【回复力度：正常】直接回答对方的问题，一次只说一个点。",
}
_PLANNER_TIMEOUT_S = 15.0
_PLANNER_HISTORY_TURNS = 6
_PLANNER_MAX_CHARS = 300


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
        with a short default. Then cut the reply to its first sentence
        or 150 chars, so the bot stays terse. Do NOT cut at a clause
        comma: in Chinese the comma often separates a setup clause from
        its payoff, and cutting there leaves a dangling half-thought
        (2026-12-07: "B费这种爱自由发挥的到他手上" lost its "就废了").
        A run-on sentence is capped at 150 chars with "…" instead.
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
        # Find the earliest cut: first sentence end. Hard cap at
        # _MAX_REPLY_CHARS (a run-on sentence gets "…" instead of a
        # mid-clause comma cut -- see the note above _MAX_REPLY_CHARS).
        cut = _MAX_REPLY_CHARS
        for i, ch in enumerate(text[:_MAX_REPLY_CHARS]):
            if ch in _SENT_END:
                cut = i + 1
                break
        if cut >= len(text):
            response.completion_text = text
        elif cut >= _MAX_REPLY_CHARS:
            response.completion_text = text[:_MAX_REPLY_CHARS].rstrip() + "…"
        else:
            response.completion_text = text[:cut].rstrip()

    @filter.on_llm_request()
    async def _planner_paraphrase(
        self, event: AstrMessageEvent, req: ProviderRequest
    ) -> None:
        """MaiBot Planner paraphrase wall (chat_anlyze).

        Before the reply model sees the message, a short Planner call
        paraphrases the situation in its own words (100-200 chars, no
        verbatim quotes). The paraphrase is appended to this call's
        system_prompt only, so it never enters conversation history.
        The reply model then answers from the paraphrase instead of
        echoing the raw message. Any failure degrades silently to a
        normal reply; the wall must never break the reply path.
        """
        umo = event.unified_msg_origin or ""
        if not umo.startswith("wechatauto:"):
            return
        try:
            if not event.get_group_id():
                return
        except Exception:  # noqa: BLE001
            return
        if os.path.exists(_PLANNER_FLAG):
            return
        prompt = (req.prompt or "").strip()
        lines = []
        for ctx in (req.contexts or [])[-_PLANNER_HISTORY_TURNS:]:
            if not isinstance(ctx, dict):
                continue
            if str(ctx.get("role") or "") not in ("user", "assistant"):
                continue
            content = ctx.get("content") or ""
            if isinstance(content, list):
                content = " ".join(
                    str(p.get("text") or "") for p in content if isinstance(p, dict)
                )
            content = str(content).strip()
            if content:
                lines.append(f"{ctx.get('role')}: {content[:200]}")
        if not prompt and not lines:
            return
        situation = "\n".join(lines)
        if prompt:
            situation += f"\nuser: {prompt[:500]}"
        # Duplicate target reminder (MaiBot #4): if this message repeats
        # a question the bot just answered, paste the bot's previous
        # reply so it does not repeat the same content. Runs before the
        # Planner call so it applies even if the Planner fails.
        ctxs = req.contexts or []
        last_reply = ""
        last_question = ""
        for i in range(len(ctxs) - 1, -1, -1):
            c = ctxs[i]
            if not isinstance(c, dict) or c.get("role") != "assistant":
                continue
            content = c.get("content") or ""
            if isinstance(content, list):
                content = " ".join(
                    str(p.get("text") or "") for p in content if isinstance(p, dict)
                )
            last_reply = str(content).strip()
            for j in range(i - 1, -1, -1):
                q = ctxs[j]
                if isinstance(q, dict) and q.get("role") == "user":
                    qc = q.get("content") or ""
                    if isinstance(qc, list):
                        qc = " ".join(
                            str(p.get("text") or "")
                            for p in qc
                            if isinstance(p, dict)
                        )
                    last_question = str(qc).strip()
                    break
            break
        if last_reply and last_question and prompt:
            # Repeat = exact match, containment, or high bigram overlap.
            drop = set(" \t\n\r，。、！？?.,!;；：:～~@")
            a = "".join(ch for ch in prompt if ch not in drop)
            b = "".join(ch for ch in last_question if ch not in drop)
            similar = False
            if a and b:
                if a == b or (len(a) >= 4 and a in b) or (len(b) >= 4 and b in a):
                    similar = True
                else:
                    ba = {a[k:k + 2] for k in range(len(a) - 1)}
                    bb = {b[k:k + 2] for k in range(len(b) - 1)}
                    if ba and bb:
                        similar = len(ba & bb) / len(ba | bb) >= 0.75
            if similar:
                req.system_prompt = (
                    (req.system_prompt or "")
                    + "\n【注意：你刚回答过类似问题】"
                    + f"你之前的回复是：{last_reply[:150]}"
                    + "不要重复相同的内容；如果对方在追问，补充新信息或换一个角度。"
                )
                logger.info("[wechat_bridge] 检测到重复问题，已附上之前的回复")
        try:
            provider = await self.context.get_using_provider_async(umo)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[wechat_bridge] Planner 取模型失败: {exc}")
            return
        if provider is None:
            return
        try:
            resp = await asyncio.wait_for(
                provider.text_chat(
                    prompt=situation + _PLANNER_PROMPT_SUFFIX,
                    contexts=[],
                    system_prompt=_PLANNER_SYSTEM,
                ),
                timeout=_PLANNER_TIMEOUT_S,
            )
            paraphrase = (resp.completion_text or "").strip()
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[wechat_bridge] Planner 转述失败: {exc}")
            return
        if not paraphrase:
            return
        if len(paraphrase) > _PLANNER_MAX_CHARS + 20:
            paraphrase = paraphrase[:_PLANNER_MAX_CHARS + 20]
        # Reply tier: the Planner's last line picks 简短/正常. Strip the
        # marker out of the paraphrase; default to 简短 when absent.
        tier_match = re.search(r"【力度：(简短|正常)】", paraphrase)
        tier = tier_match.group(1) if tier_match else "简短"
        if tier_match:
            paraphrase = (
                paraphrase[:tier_match.start()] + paraphrase[tier_match.end():]
            ).strip()
        # Plain-language explainer (user request 2026-12-04): when the
        # Planner flags an advanced term the group may not know, pass
        # its one-sentence explanation on so the reply can weave it in.
        # Strip the marker from the paraphrase; absent means no term.
        kepu_match = re.search(r"【科普：([^=】]+)=([^】]+)】", paraphrase)
        kepu = None
        if kepu_match:
            kepu = (kepu_match.group(1).strip(), kepu_match.group(2).strip())
            paraphrase = (
                paraphrase[:kepu_match.start()] + paraphrase[kepu_match.end():]
            ).strip()
        if len(paraphrase) > _PLANNER_MAX_CHARS:
            paraphrase = paraphrase[:_PLANNER_MAX_CHARS]
        req.system_prompt = (
            (req.system_prompt or "")
            + "\n[当前局面转述]\n"
            + paraphrase
            + "\n（按转述理解局面，不要逐字引用群友原话。）"
            + "\n" + _TIER_GUIDANCE[tier]
        )
        if kepu:
            req.system_prompt += (
                "\n【科普】群友可能不懂“" + kepu[0] + "”："
                + kepu[1]
                + "回话时顺带用一句话通俗解释一下，塔菲语气，别讲课。"
            )
        logger.info(
            f"[wechat_bridge] Planner 转述已附加 ({len(paraphrase)}字, 力度{tier}"
            + (f", 科普{kepu[0]}" if kepu else "")
            + ")"
        )

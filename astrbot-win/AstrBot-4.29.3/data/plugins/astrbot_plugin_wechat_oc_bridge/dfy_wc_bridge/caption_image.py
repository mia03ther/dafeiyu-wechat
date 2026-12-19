# -*- coding: utf-8 -*-
"""Vision caption for 大肥鱼 (2026-11-16, model switched 2026-11-20,
screenshot mode added 2026-11-20).
Sends an image to Qwen3-VL-Plus via DashScope (Alibaba, OpenAI-compatible)
and prints a short Chinese description. The poller will feed this
description to DeepSeek so the bot can react to pictures it cannot
itself see ("[图片：一只橘猫躺在沙发上]").
Needs a DashScope API key (free signup at dashscope.aliyun.com):
put it in C:\\dafeiyu-open\\api_keys.json as {"dashscope_api_key": "sk-..."}.
NOTE 2026-11-20: Qwen2.5-VL was retired from Bailian (model no longer
exists -> 403); switched to Qwen3-VL-Plus, which has 1M free tokens
(expiry 2027-02-18) and works with the same key.
Screenshot mode 2026-11-20: regular [图片] photos have no downloadable
URL in the io-wechat feed (only a hex token), so the poller falls back to
screenshotting the WeChat window and asking Qwen3-VL to describe the
image visible in the screenshot.
Usage:
  python3 caption_image.py <image_path_or_url>
  python3 caption_image.py --screenshot [--expect-title <group name>]
"""
import base64
import json
import os
import sys
import tempfile
import urllib.request

DASHSCOPE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"
MODEL = "qwen3-vl-plus"

def load_key():
    # VM copy first (for testing), laptop copy is the live one.
    for path in (
        os.path.expanduser("~/workspace/dafeiyu-greetings/api_keys.json"),
        r"C:\dafeiyu-open\api_keys.json",
    ):
        try:
            with open(path, "r", encoding="utf-8-sig") as f:
                key = json.load(f).get("dashscope_api_key", "")
            if key:
                return key
        except Exception:
            pass
    return ""

MAX_IMAGE_BYTES = 10 * 1024 * 1024
_IMAGE_MAGIC = (b"\x89PNG", b"\xff\xd8\xff", b"GIF87a", b"GIF89a", b"RIFF", b"BM")


def image_to_data_url(path_or_url):
    if path_or_url.startswith("http"):
        req = urllib.request.Request(path_or_url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=25) as r:
            # Bounded read: an unbounded r.read() on a hostile or broken
            # URL can balloon memory before base64 inflates it further.
            blob = r.read(MAX_IMAGE_BYTES + 1)
        mime = r.headers.get("Content-Type", "image/png").split(";")[0]
    else:
        with open(path_or_url, "rb") as f:
            blob = f.read(MAX_IMAGE_BYTES + 1)
    if len(blob) > MAX_IMAGE_BYTES:
        raise ValueError("image too large (>10MB), refusing to caption")
    if not blob.startswith(_IMAGE_MAGIC):
        raise ValueError("not an image (bad magic bytes), refusing to caption")
        ext = os.path.splitext(path_or_url)[1].lower()
        mime = {"png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                ".gif": "image/gif", ".webp": "image/webp"}.get(ext, "image/png")
    return "data:" + mime + ";base64," + base64.b64encode(blob).decode("ascii")

def call_vl(data_url, prompt):
    key = load_key()
    if not key:
        return "VISION_NO_KEY: no dashscope_api_key in api_keys.json"
    payload = {
        "model": MODEL,
        "messages": [{
            "role": "user",
            "content": [
                {"type": "image_url", "image_url": {"url": data_url}},
                {"type": "text", "text": prompt},
            ],
        }],
        "max_tokens": 300,
    }
    req = urllib.request.Request(
        DASHSCOPE_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + key},
    )
    with urllib.request.urlopen(req, timeout=60) as r:
        data = json.load(r)
    return data["choices"][0]["message"]["content"].strip()

def caption(path_or_url):
    data_url = image_to_data_url(path_or_url)
    return call_vl(data_url, "用中文描述这张图：先一句话说画面里有什么、什么氛围；"
                   "如果图里有文字，把文字内容原样写出来，不要漏掉标题和关键句子，不要客套话。")

def take_screenshot():
    """Capture the primary screen to a temp PNG, return its path or None."""
    try:
        from PIL import ImageGrab
    except ImportError:
        return None
    path = os.path.join(tempfile.gettempdir(), "dafeiyu_screenshot.png")
    img = ImageGrab.grab()
    img.save(path, "PNG")
    return path

def _group_chat_open(expected_title=""):
    """True when the WeChat window is showing a group conversation.

    Deterministic UIA check (replaces asking Qwen to read the title bar
    from pixels, which proved unreliable: 2026-12-11 the window WAS on
    the target group yet Qwen still returned VISION_WRONG_CHAT, because
    the full-screen screenshot is cluttered and the title is small).
    Two conditions, both must hold:
      1. UIA shows a mmui::ChatTitleBarChatRoomView (a group chat is open,
         not the chat list and not a 1:1 DM).
      2. last_open_chat.json names the expected group (prefix match, so a
         trailing emoji like 🔞 is fine). The record's age is ignored:
         the window stays on the last-opened chat until something switches
         it, and only the bot opens chats on this laptop.
    Returns False when UIA is unavailable or anything is unclear.
    """
    try:
        import win32gui
    except ImportError:
        return False
    hwnd = None
    wins = []
    def _cb(h, _):
        try:
            if win32gui.IsWindowVisible(h):
                wins.append((h, win32gui.GetWindowText(h) or "",
                             win32gui.GetClassName(h) or ""))
        except Exception:
            pass
    try:
        win32gui.EnumWindows(_cb, None)
    except Exception:
        return False
    for h, title, cls in wins:
        if title.lower() == "weixin" or cls == "Qt51514QWindowIcon":
            hwnd = h
            break
    if not hwnd:
        return False
    try:
        import uiautomation as auto
        root = auto.ControlFromHandle(hwnd)
    except Exception:
        return False
    found_room = {"v": False}
    def _walk(ctrl, depth=0):
        if depth > 14 or found_room["v"]:
            return
        try:
            if (ctrl.ClassName or "") == "mmui::ChatTitleBarChatRoomView":
                found_room["v"] = True
                return
        except Exception:
            return
        try:
            children = ctrl.GetChildren()
        except Exception:
            children = []
        for ch in children:
            _walk(ch, depth + 1)
            if found_room["v"]:
                return
    try:
        _walk(root)
    except Exception:
        return False
    if not found_room["v"]:
        return False
    if not expected_title:
        return True
    try:
        with open(r"C:\dafeiyu-open\last_open_chat.json",
                  "r", encoding="utf-8") as f:
            rec = json.load(f)
        name = str(rec.get("name") or "").strip()
    except Exception:
        return False
    if not name:
        return False
    return name == expected_title or name.startswith(expected_title) \
        or expected_title.startswith(name)

def caption_screenshot(expected_title=""):
    """Describe the latest image in a screenshot of the WeChat window.

    expected_title: display name of the conversation the image should
    come from. Before screenshotting, _group_chat_open verifies via UIA
    that a group conversation is open and that the last-opened chat is
    this group; otherwise return VISION_WRONG_CHAT and describe nothing
    -- the caller treats any VISION_* as "no caption".
    (2026-12-07: the window was on the chat list and Qwen described a
    list row as a poster. 2026-12-11: asking Qwen itself to read the
    title bar from the cluttered screenshot proved unreliable, so the
    check is now deterministic UIA instead.)
    """
    if not _group_chat_open(expected_title):
        return "VISION_WRONG_CHAT"
    path = take_screenshot()
    if not path:
        return "VISION_NO_PIL: Pillow not available for screenshots"
    data_url = image_to_data_url(path)
    prompt = (
        "这是一张微信聊天窗口的截图。聊天记录里可能有多张图片，"
        "请只描述最下方、最新一条消息里的那张图片或照片：先一句话说画面里有什么；"
        "如果图片里有文字，把文字内容原样写出来，不要漏掉标题和关键句子。"
        "不要描述聊天界面本身（用户名、时间、其他消息、头像、表情符号），"
        "也不要描述上面较早的图片，只关注最下面那一张。"
    )
    return call_vl(data_url, prompt)

if __name__ == "__main__":
    # The laptop console defaults to cp1252, which crashes on printing
    # Chinese captions; force UTF-8 (the poller also sets PYTHONUTF8=1).
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    if len(sys.argv) < 2:
        print("usage: caption_image.py <image_path_or_url> | --screenshot [--expect-title NAME]")
        sys.exit(2)
    if sys.argv[1] == "--screenshot":
        title = ""
        if "--expect-title" in sys.argv:
            i = sys.argv.index("--expect-title")
            if i + 1 < len(sys.argv):
                title = sys.argv[i + 1]
        print(caption_screenshot(title))
    else:
        print(caption(sys.argv[1]))

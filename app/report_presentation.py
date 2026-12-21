"""报表与通知的展示文字；不回写原始资料或更改业务判断。"""
from __future__ import annotations

import json
import re
import unicodedata


def display_text(value) -> str:
    """清除不可见控制符，将缺字及原始媒体载荷明确标示。

    不尝试猜测错误编码的原字，不移除正常中文、标点或换行。
    HTML/Markdown转义仍由各输出格式的渲染器处理。
    """
    if value is None:
        return ""
    if isinstance(value, (dict, list, tuple)):
        value = json.dumps(value, ensure_ascii=False, default=str)
    text = str(value).replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r'(?:<\?xml[^>]*>\s*)?<msg\b[^>]*>.*?</msg\s*>',
                  '〔媒体内容，见原始记录〕', text, flags=re.I | re.S)
    text = re.sub(r'<(?:videomsg|img|voicemsg)\b[^>]*(?:/>|>.*?</(?:videomsg|img|voicemsg)>)',
                  '〔媒体内容，见原始记录〕', text, flags=re.I | re.S)
    visible = []
    for char in text:
        category = unicodedata.category(char)
        if char == "\ufffd" or category == "Cs":
            visible.append("〔原文缺字〕")
        elif char in "\n\t":
            visible.append(char)
        elif category not in {"Cc", "Cf"}:
            visible.append(char)
    text = unicodedata.normalize("NFC", "".join(visible))
    text = "\n".join(re.sub(r'[\t \u00a0\u3000]+', ' ', line).strip() for line in text.split("\n"))
    return re.sub(r'\n{3,}', '\n\n', text).strip()


def first_sentences(value, limit=140, fallback="待补充") -> str:
    """通知用可见短句：优先保留完整句子，确需缩略时明确标示。"""
    text = " ".join(display_text(value).split())
    if not text:
        return fallback
    if len(text) <= limit:
        return text
    sentences = re.findall(r'.+?(?:[。！？!?；;](?:\s|$)?|$)', text)
    chosen = ""
    for sentence in sentences:
        if len(chosen + sentence) > limit:
            break
        chosen += sentence
    if chosen:
        return chosen.strip() + "（详见日报）"
    # 无句号的长标题仍明确显示省略，绝不伪装成完整原文。
    return text[:max(1, limit - 1)].rstrip("，、：;； ") + "…（详见日报）"


def markdown_text(value) -> str:
    """用户资料只作Markdown文字展示，不形成标题、列表或链接。"""
    text = display_text(value)
    return re.sub(r'([\\`*_\[\]<>#!|])', r'\\\1', text)

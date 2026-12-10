from __future__ import annotations

import logging
import re
from typing import Any

import httpx

logger = logging.getLogger(__name__)

_SENTENCE_END_RE = re.compile(r"([。！？!?]+)")


def format_readable_paragraphs(text: str, target_chars: int = 220) -> str:
    """Group sentences into clean paragraphs strictly at sentence-ending punctuation (。！？!?),
    never splitting in the middle of a clause.
    """
    cleaned = re.sub(r"\r\n?", "\n", (text or "")).strip()
    if not cleaned:
        return ""
    # Preserve explicit paragraph breaks if already well-formatted, while merging mid-sentence single breaks
    raw_lines = [ln.strip() for ln in cleaned.split("\n") if ln.strip()]
    merged_parts: list[str] = []
    for ln in raw_lines:
        if not merged_parts:
            merged_parts.append(ln)
            continue
        prev = merged_parts[-1]
        if prev.endswith(("。", "！", "？", "!", "?", "”", "」", "》")) and len(prev) >= target_chars:
            merged_parts.append(ln)
        else:
            merged_parts[-1] = prev + ln

    paragraphs: list[str] = []
    for block in merged_parts:
        tokens = _SENTENCE_END_RE.split(block)
        sentences: list[str] = []
        i = 0
        while i < len(tokens):
            body = tokens[i]
            punct = tokens[i + 1] if i + 1 < len(tokens) else ""
            sent = (body + punct).strip()
            if sent:
                sentences.append(sent)
            i += 2

        buf: list[str] = []
        buf_len = 0
        for s in sentences:
            buf.append(s)
            buf_len += len(s)
            if buf_len >= target_chars and s.endswith(("。", "！", "？", "!", "?")):
                paragraphs.append("".join(buf))
                buf = []
                buf_len = 0
        if buf:
            paragraphs.append("".join(buf))

    return "\n\n".join(p.strip() for p in paragraphs if p.strip())


def _split_chunks_at_sentences(text: str, max_chunk_chars: int = 2000) -> list[str]:
    paras = [p.strip() for p in re.split(r"\n+", text) if p.strip()]
    chunks: list[str] = []
    cur: list[str] = []
    cur_len = 0

    for p in paras:
        if len(p) > max_chunk_chars:
            if cur:
                chunks.append("\n\n".join(cur))
                cur = []
                cur_len = 0
            # Split oversized paragraph at sentence boundaries
            tokens = _SENTENCE_END_RE.split(p)
            sub_buf: list[str] = []
            sub_len = 0
            i = 0
            while i < len(tokens):
                sent = (tokens[i] + (tokens[i + 1] if i + 1 < len(tokens) else "")).strip()
                i += 2
                if not sent:
                    continue
                if sub_len + len(sent) > max_chunk_chars and sub_buf:
                    chunks.append("".join(sub_buf))
                    sub_buf = []
                    sub_len = 0
                sub_buf.append(sent)
                sub_len += len(sent)
            if sub_buf:
                chunks.append("".join(sub_buf))
            continue

        if cur_len + len(p) + 2 > max_chunk_chars and cur:
            chunks.append("\n\n".join(cur))
            cur = []
            cur_len = 0
        cur.append(p)
        cur_len += len(p) + 2

    if cur:
        chunks.append("\n\n".join(cur))
    return chunks


def proofread_transcript_with_llm(
    raw_text: str,
    *,
    title: str = "",
    base_url: str,
    api_key: str,
    model: str = "deepseek-flash",
    timeout_sec: float = 45.0,
    transport: httpx.BaseTransport | None = None,
) -> str:
    """Faithful, zero-summarization LLM post-correction for ASR transcripts:
    - Fixes obvious homophone typos, English tech/AI proper nouns (e.g. DeepMind, GPT-5.2, xAI, Claude, Obsidian),
      and broken acoustic sentence splits;
    - Strictly preserves length & spoken meaning; falls back per chunk if LLM fails or tries to summarize.
    """
    formatted = format_readable_paragraphs(raw_text)
    if not formatted or not api_key:
        return formatted

    chunks = _split_chunks_at_sentences(formatted, max_chunk_chars=2000)
    endpoint = f"{base_url.rstrip('/')}/chat/completions"
    system_prompt = (
        "你是专业中文短视频逐字稿校对编辑。请结合视频标题和上下文，对语音识别（ASR）初稿进行轻量、高保真校对：\n"
        "1. 仅修正明显的同音错别字、中英文专有名词（如 AI 模型/公司/人名/技术术语）、误断句、多余句号与标点，并按语义自然分段；\n"
        "2. 严禁总结、缩写、删减口播内容、改写原句风格或凭空编造未说过的信息；输出字数必须与输入初稿高度接近；\n"
        "3. 只输出校对后的纯文本正文，不要附加任何解释、前后缀或 Markdown 代码块。"
    )

    corrected_chunks: list[str] = []
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    with httpx.Client(transport=transport, timeout=timeout_sec) as client:
        for idx, chunk in enumerate(chunks):
            user_prompt = (
                f"视频标题：{(title or '无标题')[:200]}\n"
                f"第 {idx + 1}/{len(chunks)} 段 ASR 初稿：\n"
                f"<TRANSCRIPT>\n{chunk}\n</TRANSCRIPT>"
            )
            body: dict[str, Any] = {
                "model": model,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                "temperature": 0.1,
                "max_tokens": min(4096, max(1200, int(len(chunk) * 2.2))),
            }
            if model.startswith("deepseek-flash") or model == "deepseek-chat":
                body["thinking"] = {"type": "disabled"}

            try:
                resp = client.post(endpoint, headers=headers, json=body)
                if resp.status_code != 200:
                    logger.warning("Transcript LLM proofread chunk %s/%s HTTP %s; keeping ASR chunk", idx + 1, len(chunks), resp.status_code)
                    corrected_chunks.append(chunk)
                    continue
                data = resp.json()
                choices = data.get("choices") or []
                content = str(((choices[0].get("message") or {}).get("content")) or "").strip() if choices else ""
                # Strip accidental wrapper tags if model echoed <TRANSCRIPT>
                content = re.sub(r"^<TRANSCRIPT>\s*|\s*</TRANSCRIPT>$", "", content, flags=re.IGNORECASE).strip()
                # Anti-summarization / anti-hallucination length guard
                if not content or len(content) < int(len(chunk) * 0.65) or len(content) > int(len(chunk) * 1.45):
                    logger.warning(
                        "Transcript LLM proofread chunk %s/%s length guard triggered (%s -> %s); keeping ASR chunk",
                        idx + 1,
                        len(chunks),
                        len(chunk),
                        len(content),
                    )
                    corrected_chunks.append(chunk)
                    continue
                corrected_chunks.append(content)
            except Exception as exc:
                logger.warning("Transcript LLM proofread chunk %s/%s failed (%s); keeping ASR chunk", idx + 1, len(chunks), type(exc).__name__)
                corrected_chunks.append(chunk)

    return "\n\n".join(c.strip() for c in corrected_chunks if c.strip())

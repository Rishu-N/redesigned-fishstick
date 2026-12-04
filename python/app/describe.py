"""Writes the short description shown for each enabled model, from OpenRouter's own write-up of it.

Only lasting facts go in the text. Price, speed and context are always shown live next to it.
"""

from __future__ import annotations

import asyncio
import html
import json
import logging
import re
from typing import TYPE_CHECKING

import httpx
from pydantic import BaseModel, Field

from . import openrouter as orx
from .shortlist import ShortlistEntry

if TYPE_CHECKING:
    from .main import AppState

log = logging.getLogger("router.describe")
NO_SIZE = "Size not published"
#: Free, so descriptions cost nothing, and tried in order. Only public text is sent: free models may log prompts.
WRITERS = ("nvidia/nemotron-3-ultra-550b-a55b:free", "nvidia/nemotron-3.5-super-vl:free")
RETRY_DELAYS = (5, 20)  # free models are often briefly rate-limited
PROMPT = """Write about an AI model for a smart reader who isn't an engineer and is deciding which model to use.
Use ONLY the facts below; never guess. Reply with JSON only:
{"size": "", "about": "", "role": "", "strengths": [], "weaknesses": []}
- size: parameter count, e.g. "552B parameters (16B active)". Prefer the write-up over the file count. "" if not stated.
- about: 3 full sentences, 300 to 480 characters in total. First: what it does best, with 2 or 3 concrete example tasks.
  Second: what sets it apart from similar models, and why that matters to the reader. Third: when to pick it, and when
  something else would be better. Every task and feature must come from the facts, not from what similar models do.
  Say what a feature lets people DO, never how it's built: no architecture names, parameters, embeddings, caching, attention,
  mixture-of-experts, "multimodal", "agentic" or "long-horizon". For example, write "reads images as well as text" and "can
  keep working through jobs with many steps". No prices, speeds or marketing words.
  Don't start with "It is" or the model's name.
- role: what it's best for, in 4 to 10 words, specific enough to tell it apart from other models.
- strengths: 3 phrases of 3 to 8 words, each a concrete ability in the same plain words.
- weaknesses: up to 2 phrases of 3 to 8 words, only limits the facts state. [] if none.

Example of the style for "about" (a made-up model):
"Best for turning long documents into something useful, such as summarising contracts, comparing reports or pulling dates out
of emails. Unlike most small models it reads tables and scanned pages directly, so you don't have to convert files first. Pick
it for paperwork in bulk; for writing code or solving maths problems, a reasoning model will do better." """


class Details(BaseModel):
    """Everything written automatically about a model. Field names match ShortlistEntry."""

    about: str = Field(min_length=1)
    size: str = NO_SIZE
    role: str = ""
    strengths: list[str] = []
    weaknesses: list[str] = []

    def apply(self, entry: ShortlistEntry) -> None:
        def clean(text: str, limit: int) -> str:
            return orx.untrusted(text).strip()[:limit]

        entry.about, entry.size = clean(self.about, 800) or entry.id, clean(self.size, 80) or NO_SIZE
        entry.role = clean(self.role, 200) or entry.role
        entry.strengths = [clean(x, 80) for x in self.strengths[:3]]
        entry.weaknesses = [clean(x, 80) for x in self.weaknesses[:2]]


async def _get(url: str) -> str | None:
    """Public pages only, with a separate client: the main one would attach our OpenRouter key."""
    try:
        async with httpx.AsyncClient(timeout=15, trust_env=False, follow_redirects=True) as client:
            r = await client.get(url)
            return r.text if r.status_code == 200 else None
    except httpx.HTTPError:
        return None


async def _full_text(model_id: str, short: str) -> str:
    """OpenRouter's API cuts descriptions short, so find the full one on the model's page."""
    start = short.removesuffix("...").strip()[:60]
    page = await _get(f"https://openrouter.ai/{model_id}") if start else None
    if not page:
        return short
    text = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", "", re.sub(r"(?s)<(script|style).*?</\1>", " ", page))))
    at = text.find(start)
    if at < 0:
        return short
    # The write-up ends where the page's buttons and tables begin.
    return re.split(r"Show more|ModalitiesIn /|ModalitiesPrice", text[at:at + 4000])[0].replace("Opens in new tab", "")[:3000]


async def _file_count(hugging_face_id: str | None) -> str | None:
    if not hugging_face_id or not re.fullmatch(r"[\w.-]+/[\w.-]+", hugging_face_id):
        return None
    try:
        data = json.loads(await _get(f"https://huggingface.co/api/models/{hugging_face_id}?expand[]=safetensors") or "{}")
        total = (data.get("safetensors") or {}).get("total")
    except (ValueError, AttributeError):
        return None
    return f"{total / 1e9:.3g}B parameters" if total else None


async def describe(state: AppState, model_id: str) -> Details:
    """Falls back to OpenRouter's own short description if the free model can't write one."""
    try:
        r = await state.http.get(f"/model/{model_id}", timeout=10)
        info = (r.json().get("data") or {}) if r.status_code == 200 else {}
    except (httpx.HTTPError, ValueError):
        info = {}
    short = str(info.get("description") or "")
    text, files = await asyncio.gather(_full_text(model_id, short), _file_count(info.get("hugging_face_id")))
    if text:
        facts = {"name": info.get("name"), "write_up": text, "parameters_in_published_files": files,
                 "open_weights": info.get("is_open_weight"), "architecture": info.get("architecture")}
        for writer, delay in ((WRITERS[0], RETRY_DELAYS[0]), (WRITERS[0], RETRY_DELAYS[1]), (WRITERS[1], None)):
            try:
                details = await _write(state, writer, facts)
                details.size = details.size.strip() or files or NO_SIZE
                return details
            except (orx.ProxyError, KeyError, IndexError, TypeError, ValueError) as e:  # ValueError: not valid JSON details
                log.info("Could not write details for %s: %s", model_id, type(e).__name__)
            if delay is None:
                break
            await asyncio.sleep(delay)
    return Details(about=short or model_id, size=files or NO_SIZE)


async def _write(state: AppState, writer: str, facts: dict) -> Details:
    data = await orx.complete(state.http, {
        "model": writer, "max_tokens": 12_000,  # mostly thinking
        "response_format": {"type": "json_object"},
        "messages": [{"role": "system", "content": PROMPT}, {"role": "user", "content": json.dumps(facts)}],
    })
    content = str(data["choices"][0]["message"]["content"])
    return Details.model_validate_json(content[content.index("{"):content.rindex("}") + 1])


async def fill(state: AppState, entries: list[ShortlistEntry]) -> None:
    """Describe every entry that has no description yet."""
    missing = [e for e in entries if not e.about.strip()]
    gate = asyncio.Semaphore(2)  # each model page is ~2 MB of HTML

    async def one(entry: ShortlistEntry) -> None:
        async with gate:
            (await describe(state, entry.id)).apply(entry)

    await asyncio.gather(*map(one, missing))

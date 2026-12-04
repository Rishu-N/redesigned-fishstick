"""REST API (Bearer API key)."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel
from starlette.datastructures import UploadFile

from . import budgets, router, transcribe
from . import openrouter as orx
from .catalog import (
    ModelFilter,
    Priority,
    Sort,
    filter_shortlist,
    recommend,
    search_all,
)
from .security import client_ip

router_api = APIRouter(prefix="/v1")


def require_key(request: Request) -> str:
    state = request.app.state.app
    return state.auth.authenticate(request.headers.get("authorization"), client_ip(request, state.settings))


Kid = Annotated[str, Depends(require_key)]


def _filter(
    input_modality: str | None = None, output_modality: str | None = None, tier: str | None = None,
    min_context: int | None = None, max_input_price: float | None = None, max_output_price: float | None = None,
    require_tools: bool = False, sort: Sort = "none", limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> ModelFilter:
    return ModelFilter(**locals())


@router_api.get("/models")
async def list_models(request: Request, _: Kid, f: Annotated[ModelFilter, Depends(_filter)]):
    catalog = await request.app.state.app.catalog.get()
    return {"updated_at": catalog.updated_at, "default_model": catalog.default_model,
            "data": [m.model_dump() for m in filter_shortlist(catalog.shortlist, f)]}


@router_api.get("/models/{model_id:path}")
async def get_model(request: Request, model_id: str, _: Kid):
    catalog = await request.app.state.app.catalog.get()
    m = catalog.get(model_id) or next((c for c in catalog.all if c.id == model_id), None)
    return m.model_dump() if m else JSONResponse({"error": {"message": "Model not found"}}, 404)


@router_api.get("/catalog")
async def catalog_search(request: Request, _: Kid, f: Annotated[ModelFilter, Depends(_filter)],
                         q: Annotated[str, Query(max_length=100)] = ""):
    catalog = await request.app.state.app.catalog.get()
    return {"total_models": catalog.total_models, "data": [m.model_dump() for m in search_all(catalog.all, q, f)]}


class RecommendBody(BaseModel):
    input_modalities: list[str] | None = None
    output_modalities: list[str] | None = None
    min_context: int | None = None
    max_blended_price_per_mtok: float | None = None
    require_tools: bool = False
    priority: Priority = "balanced"
    limit: int = 5


@router_api.post("/recommend")
async def recommend_models(request: Request, body: RecommendBody, _: Kid):
    catalog = await request.app.state.app.catalog.get()
    return {"data": [r.model_dump() for r in recommend(catalog.shortlist, **body.model_dump())]}


@router_api.get("/usage")
async def usage(request: Request, kid: Kid):
    """Spend vs daily/weekly/monthly budgets for this key and for the whole server."""
    state = request.app.state.app
    report = budgets.report(state.db, state.settings, kid).model_dump()
    return {**report, "openrouter_account": await state.chat.openrouter_account()}


@router_api.post("/chat/completions")
async def chat_completions(request: Request, kid: Kid):
    state = request.app.state.app
    try:
        raw = await request.json()
    except ValueError:
        raise orx.ProxyError(400, "Invalid JSON") from None
    decision = None
    if isinstance(raw, dict) and raw.get("model") == "auto" and isinstance(raw.get("messages"), list):
        decision = await state.chat.plan_route(raw["messages"], kid, needs_json="response_format" in raw,
                                               needs_tools=bool(raw.get("tools")), max_tokens=raw.get("max_tokens"))
        if decision.model is None:
            raise orx.ProxyError(422, f"No enabled model can handle this request: {decision.reason}")
        raw["model"] = decision.model
    if isinstance(raw, dict) and raw.get("stream") is True:
        return orx.StreamResponse(await state.chat.stream(kid, raw, decision))
    data = await state.chat.complete(kid, raw, "rest", decision=decision)
    if decision:
        data["routing"] = {"model": decision.model, "reason": decision.reason, "task": decision.profile.task,
                           "difficulty": decision.profile.difficulty}
    return data


@router_api.post("/audio/transcriptions")
async def transcriptions(request: Request):
    """Transcribe an uploaded audio file (multipart: file, model?, language?). Accepts an API key or a one-time upload
    ticket from the `transcribe_audio` MCP tool. Auth and size are checked before any of the body is read."""
    state = request.app.state.app
    ticket = state.tickets.redeem(request.headers.get("authorization"), "audio")
    kid = ticket.kid if ticket else require_key(request)
    length = request.headers.get("content-length") or ""
    if not length.isdigit():
        raise orx.ProxyError(411, "Content-Length is required")
    if int(length) > transcribe.MAX_BYTES + 10_000:
        raise orx.ProxyError(413, "Audio file too large (max 25 MB). Compress it to mp3 or split it.")
    async with request.form(max_files=1, max_fields=5) as form:
        file = form.get("file")
        if not isinstance(file, UploadFile):
            raise orx.ProxyError(400, "Send the audio as a multipart field named 'file'")
        model = ticket.data["model"] if ticket else str(form.get("model") or "auto")
        language = ticket.data["language"] if ticket else (str(form.get("language") or "")[:8] or None)
        return await state.transcriber.run(kid, model, file, language)


@router_api.post("/delegate")
async def delegate_files(request: Request):
    """Run a task over uploaded text files and return plain text. Used through the `delegate_file` MCP tool's command."""
    state = request.app.state.app
    ticket = state.tickets.redeem(request.headers.get("authorization"), "delegate")
    if ticket is None:
        require_key(request)  # also throttles guesses
        raise orx.ProxyError(400, "Use the command from the delegate_file tool")
    parts = []
    async with request.form(max_files=10, max_fields=1) as form:
        for file in form.getlist("file"):
            try:
                parts.append(f"### {file.filename}\n{(await file.read()).decode()}")
            except (AttributeError, UnicodeDecodeError):
                raise orx.ProxyError(415, "Only text files can be sent") from None
    task = dict(ticket.data)
    messages = router.messages_from(task["task"], "\n\n".join(parts) or None)
    hints = {"task_hint": task["task_type"], "difficulty_hint": task["difficulty"]}
    decision = None if task["model"] else await state.chat.plan_route(messages, ticket.kid, **hints)
    if decision and (decision.model is None or not decision.clears_bar):
        raise orx.ProxyError(422, "No enabled model is good enough for this task. Do it yourself, or name a model.")
    system = "You handle a delegated task. Reply with only the finished content, ready to save to a file: no preamble or comments."
    body = {"model": task["model"] or decision.model, "messages": [{"role": "system", "content": system}, *messages]}
    model = (await state.catalog.get()).get(body["model"])
    if model and model.capabilities.reasoning and not model.capabilities.reasoning_mandatory and task["difficulty"] != "hard":
        body["reasoning"] = {"enabled": False}  # routine text work: thinking costs several times more than the answer
    data = await state.chat.complete(ticket.kid, body, "delegate", task["task_type"], decision)
    choice = (data.get("choices") or [{}])[0]
    text = (choice.get("message") or {}).get("content")
    if not text or not str(text).strip():
        raise orx.ProxyError(502, "The model returned nothing. Do the task yourself instead of retrying.")
    return PlainTextResponse(orx.untrusted(str(text)), headers={
        "x-model": str(data.get("model") or body["model"]), "x-cost-usd": str((data.get("usage") or {}).get("cost")),
        "x-cut-short": "yes" if choice.get("finish_reason") == "length" else "no"})


class RunBody(BaseModel):
    model: str
    input: dict


@router_api.post("/run")
async def run_model(request: Request, body: RunBody, kid: Kid):
    """Run an image, speech, decisions, embeddings or rerank model. `input` uses OpenRouter's field names."""
    return (await request.app.state.app.media.run(kid, body.model, body.input)).model_dump()


class RouteBody(BaseModel):
    messages: list[dict]
    task_type: router.TaskKind | None = None
    difficulty: router.Difficulty | None = None
    output_modalities: list[str] | None = None
    needs_tools: bool = False
    needs_json: bool = False


@router_api.post("/route")
async def route(request: Request, body: RouteBody, _kid: Kid):
    """Dry run: which model would be chosen, why, and the estimated saving vs the reference model."""
    decision = await request.app.state.app.chat.plan_route(
        body.messages, _kid, task_hint=body.task_type, difficulty_hint=body.difficulty,
        output_modalities=body.output_modalities, needs_tools=body.needs_tools, needs_json=body.needs_json)
    return decision.model_dump()

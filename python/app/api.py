"""REST API (Bearer API key)."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel

from . import budgets, router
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
        return StreamingResponse(await state.chat.stream(kid, raw, decision), media_type="text/event-stream")
    data = await state.chat.complete(kid, raw, "rest", decision=decision)
    if decision:
        data["routing"] = {"model": decision.model, "reason": decision.reason, "task": decision.profile.task,
                           "difficulty": decision.profile.difficulty}
    return data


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

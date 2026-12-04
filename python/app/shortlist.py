"""Default curated shortlist. Editable at runtime from the admin UI (stored in the database)."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, Field

Tier = Literal["frontier", "balanced", "budget", "free", "media", "router"]
MAX_SHORTLIST = 40
#: OpenRouter provider slug, e.g. "azure", "deepinfra/fp8" or "baseten/fp4/us".
ProviderSlug = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9._/-]{0,79}$")]


class ShortlistEntry(BaseModel):
    id: str = Field(max_length=128)
    role: str = Field(max_length=200, description="Editorial positioning shown to Claude")
    tier: Tier = "budget"
    #: Written automatically when empty (see describe.py). Clear it to have it rewritten.
    about: str = Field("", max_length=800)
    size: str = Field("", max_length=80)
    strengths: list[str] = Field(default_factory=list, max_length=10)
    weaknesses: list[str] = Field(default_factory=list, max_length=10)
    #: Only these providers may serve the model. Empty = OpenRouter chooses.
    providers: list[ProviderSlug] = Field(default_factory=list, max_length=20)
    #: Optional per-task quality overrides in [0, 1] used by the router (e.g. {"code_gen": 0.8}).
    scores: dict[str, float] = Field(default_factory=dict, max_length=20)


class ShortlistConfig(BaseModel):
    models: list[ShortlistEntry] = Field(min_length=1, max_length=MAX_SHORTLIST)
    default_model: str = Field(description="Used by the `delegate` tool when no model is given")


def _e(id: str, role: str, tier: Tier) -> ShortlistEntry:
    return ShortlistEntry(id=id, role=role, tier=tier)


DEFAULT_CONFIG = ShortlistConfig(
    default_model="deepseek/deepseek-v4.1-flash",
    models=[
        # Budget / fast: the main offload targets
        _e("deepseek/deepseek-v4.1-flash", "Ultra-cheap bulk text: summaries, extraction, rewriting", "budget"),
        _e("anthropic/claude-haiku-5.5", "Fast, cheap, reliable tool calling", "budget"),
        _e("google/gemini-4-neon", "Fast multimodal (image/audio/video input)", "budget"),
        _e("openai/gpt-6.1-terra", "Cheap OpenAI generalist", "budget"),
        _e("minimax/minimax-m3", "Cheap long-context model", "budget"),
        # Balanced
        _e("deepseek/deepseek-v4-pro", "High capability at low cost", "balanced"),
        _e("qwen/qwen4-max", "Strong generalist", "balanced"),
        _e("z-ai/glm-5.4", "1M context, vision + video input, reasoning", "balanced"),
        _e("moonshotai/kimi-k3.1-pro", "Long-context agentic work", "balanced"),
        _e("google/gemini-4-hydrogen", "Balanced multimodal, very long context", "balanced"),
        # Free
        _e("nvidia/nemotron-3.5-super-vl:free", "Free vision-language model (rate-limited upstream)", "free"),
        # Media generation
        _e("google/gemini-nano-banana-2.1", "Image generation and editing", "media"),
        _e("google/gemini-omni-1.2-flash", "Video generation", "media"),
    ],
)

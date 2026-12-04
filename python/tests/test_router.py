import pytest

from app import router
from app.catalog import Capabilities, Catalog, CompactModel, ModelInfo, Pricing, Speed


def model(id, tier, pin, pout, *, inputs=("text",), outputs=("text",), ctx=200_000, tools=True, reasoning=False):
    return ModelInfo(
        id=id, name=id, role="", tier=tier, description="", input_modalities=list(inputs), output_modalities=list(outputs),
        context_length=ctx, max_output_tokens=None, knowledge_cutoff=None,
        pricing=Pricing(input_per_mtok=pin, output_per_mtok=pout, cache_read_per_mtok=None, other={}),
        capabilities=Capabilities(tools=tools, structured_outputs=True, reasoning=reasoning, reasoning_mandatory=False,
                                  moderated=False),
        speed=Speed(throughput_tps_median=None, throughput_tps_best=None, latency_median=None, uptime_1d_best=None,
                    provider_count=2, providers=[]),
        strengths=[], weaknesses=[],
    )


@pytest.fixture
def catalog():
    shortlist = [
        model("cheap/text", "budget", 0.05, 0.5, ctx=64_000),
        model("cheap/vision", "budget", 0.1, 0.6, inputs=("text", "image")),
        model("mid/model", "balanced", 0.5, 2.0, reasoning=True),
        model("big/model", "frontier", 3.0, 15.0, inputs=("text", "image", "audio"), ctx=1_000_000, reasoning=True),
        model("free/model", "free", 0, 0),
        model("img/gen", "media", 1.0, 5.0, inputs=("text",), outputs=("text", "image")),
    ]
    ref = CompactModel(id="ref/sonnet", name="ref", input_modalities=["text"], output_modalities=["text"],
                       context_length=200_000, input_per_mtok=3.0, output_per_mtok=15.0, tools=True, reasoning=True,
                       created=0)
    return Catalog(updated_at=0, default_model="cheap/text", total_models=7, shortlist=shortlist, all=[ref])


def decide(catalog, text, **kw):
    hints = {k: kw.pop(k) for k in list(kw) if k in ("task_hint", "difficulty_hint", "output_modalities")}
    msgs = kw.pop("messages", None) or [{"role": "user", "content": text}]
    return router.route(catalog, router.profile_request(msgs, **hints), reference_model="ref/sonnet", **kw)


def test_easy_task_goes_to_cheapest(catalog):
    d = decide(catalog, "Summarize this paragraph in two short sentences: the cat sat on the mat.")
    assert d.profile.task == "summarize" and d.profile.difficulty == "easy"
    assert d.model == "cheap/text" and d.est_savings_pct > 90


def test_free_and_media_models_excluded_by_default(catalog):
    d = decide(catalog, "Summarize: hello")
    assert "free tier" in d.excluded["free/model"] and d.excluded["img/gen"] == "media-generation model"
    with_free = decide(catalog, "Summarize: hello", allow_free=True)
    assert "free/model" not in with_free.excluded  # eligible, but its 0.5 prior is below even the easy bar
    assert any(c.id == "free/model" and not c.clears_bar for c in with_free.candidates)


def test_hard_security_task_needs_strong_model(catalog):
    d = decide(catalog, "Do a security review of this auth service for privilege escalation and race conditions "
                        "in the distributed session store")
    assert d.profile.task == "security" and d.profile.difficulty == "hard"
    assert d.model == "big/model" and d.quality_bar > 0.85


def test_medium_task_prefers_cheapest_that_clears_bar(catalog):
    d = decide(catalog, "Write a function that merges overlapping intervals", difficulty_hint="medium")
    assert d.profile.task == "code_gen" and d.model == "mid/model"  # budget tier (0.62) < bar 0.70


def test_image_input_narrows_to_vision_models(catalog):
    msgs = [{"role": "user", "content": [{"type": "text", "text": "What is in this picture?"},
                                         {"type": "image_url", "image_url": {"url": "https://x/y.png"}}]}]
    d = decide(catalog, "", messages=msgs)
    assert d.model == "cheap/vision"
    assert "cannot read image" in d.excluded["cheap/text"]


def test_image_output_requires_generator(catalog):
    d = decide(catalog, "Draw a logo", output_modalities=["image"])
    assert d.model == "img/gen"


def test_context_window_filter(catalog):
    big = "word " * 300_000  # ~375k tokens
    d = decide(catalog, "Summarize this:\n" + big)
    assert d.profile.task == "long_context" and d.model == "big/model"
    assert "context" in d.excluded["cheap/text"]


def test_admin_score_override_lets_cheap_model_win(catalog):
    profile = router.profile_request([{"role": "user", "content": "Write a function to parse dates"}],
                                     difficulty_hint="hard")
    d = router.route(catalog, profile, score_overrides={"cheap/text": {"code_gen": 0.9}})
    assert d.model == "cheap/text"


def test_falls_back_to_strongest_when_nothing_clears_bar(catalog):
    profile = router.profile_request([{"role": "user", "content": "exploit analysis"}], difficulty_hint="hard",
                                     task_hint="security")
    d = router.route(catalog, profile, score_overrides={"big/model": {"security": 0.5}})
    assert not d.clears_bar and not d.candidates[0].clears_bar and "strongest" in d.reason


@pytest.mark.parametrize(("text", "lang", "natural"), [
    ("Fix this:\n```python\ndef f(x):\n    return x\n```", "python", "en"),
    ("这个函数是做什么的？请解释一下这个代码的逻辑和用途", None, "zh/ja"),
    ("SELECT name FROM users WHERE id = 1 -- why is this slow?", "sql", "en"),
])
def test_language_detection(text, lang, natural):
    p = router.profile_request([{"role": "user", "content": text}])
    assert p.programming_language == lang and p.natural_language == natural


def test_reference_cost():
    cat = Catalog(updated_at=0, default_model="", total_models=0, shortlist=[], all=[
        CompactModel(id="r", name="r", input_modalities=[], output_modalities=[], context_length=1, input_per_mtok=3.0,
                     output_per_mtok=15.0, tools=False, reasoning=False, created=0)])
    assert router.reference_cost(cat, "r", 1_000_000, 100_000) == pytest.approx(4.5)
    assert router.reference_cost(cat, "missing", 1, 1) is None


def test_models_that_always_think_are_not_picked(catalog):
    for m in catalog.shortlist:
        if m.id == "mid/model":
            m.capabilities.reasoning_mandatory = True
    d = decide(catalog, "Summarise this", difficulty_hint="medium")
    assert d.model != "mid/model" and "mid/model" in d.excluded

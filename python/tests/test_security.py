import logging

import pytest
from cryptography.exceptions import InvalidTag
from pydantic import SecretStr

from app import openrouter as orx
from app.catalog import Capabilities, Catalog, ModelInfo, Pricing, Speed
from app.config import Settings
from app.crypto import Crypto
from app.db import Database
from app.security import Authenticator, AuthError, FailureThrottle, RedactingFilter

MASTER = "m" * 40


@pytest.fixture
def settings(tmp_path):
    return Settings(
        openrouter_api_key=SecretStr("sk-or-v1-supersecretvalue"),
        admin_token=SecretStr("a" * 40),
        master_secret=SecretStr(MASTER),
        database_path=tmp_path / "t.db",
        max_tokens_cap=1000,
        per_key_daily_usd=1.0,
    )


@pytest.fixture
def crypto():
    return Crypto(MASTER)


@pytest.fixture
def db(settings, crypto):
    return Database(settings.database_path, crypto)


def make_catalog() -> Catalog:
    model = ModelInfo(
        id="cheap/model", name="Cheap", role="r", tier="budget", description="", input_modalities=["text"],
        output_modalities=["text"], context_length=100_000, max_output_tokens=None, knowledge_cutoff=None,
        pricing=Pricing(input_per_mtok=1.0, output_per_mtok=2.0, cache_read_per_mtok=None, other={}),
        capabilities=Capabilities(tools=True, structured_outputs=True, reasoning=False, reasoning_mandatory=False, moderated=False),
        speed=Speed(throughput_tps_median=None, throughput_tps_best=None, latency_median=None, uptime_1d_best=None,
                    provider_count=1, providers=[]),
        strengths=[], weaknesses=[],
    )
    return Catalog(updated_at=0, default_model=model.id, total_models=1, shortlist=[model], all=[])


# ---- crypto ----
def test_key_roundtrip(crypto):
    k = crypto.new_key()
    kid, secret = crypto.parse_key(k.full)
    assert kid == k.kid and crypto.verify(secret, crypto.mac(k.secret))
    assert not crypto.verify(secret + "x", crypto.mac(k.secret))
    assert crypto.parse_key("ork_short") is None


def test_pepper_changes_mac():
    k = Crypto.new_key()
    assert Crypto(MASTER).mac(k.secret) != Crypto("n" * 40).mac(k.secret)


def test_field_encryption_is_authenticated(crypto):
    ct = crypto.encrypt("alice", aad="kid1")
    assert "alice" not in ct and crypto.decrypt(ct, aad="kid1") == "alice"
    with pytest.raises(InvalidTag):
        crypto.decrypt(ct, aad="kid2")  # ciphertext bound to its row


def test_db_stores_no_plaintext(db, crypto, settings):
    k = crypto.new_key()
    db.create_key(k.kid, crypto.mac(k.secret), "secret-name")
    raw = b"".join(p.read_bytes() for p in settings.database_path.parent.glob("t.db*"))
    assert b"secret-name" not in raw and k.secret.encode() not in raw
    assert db.list_keys()[0].name == "secret-name"


# ---- auth ----
def test_auth_throttle_and_valid_key_passes(db, crypto, settings):
    auth = Authenticator(settings, db, crypto)
    k = crypto.new_key()
    db.create_key(k.kid, crypto.mac(k.secret), "n")
    with pytest.raises(AuthError) as e1:
        auth.authenticate("Bearer ork_aaaaaaaaaaa_" + "b" * 43, "1.1.1.1")
    assert e1.value.status == 401
    with pytest.raises(AuthError) as e2:
        auth.authenticate("Bearer wrong", "1.1.1.1")
    assert e2.value.status == 429  # second failure inside 5 s is throttled
    assert auth.authenticate(f"Bearer {k.full}", "1.1.1.1") == k.kid  # valid key not locked out


def test_revocation_is_immediate(db, crypto, settings):
    auth = Authenticator(settings, db, crypto)
    k = crypto.new_key()
    db.create_key(k.kid, crypto.mac(k.secret), "n")
    assert auth.authenticate(f"Bearer {k.full}", "2.2.2.2") == k.kid
    db.revoke_key(k.kid)
    with pytest.raises(AuthError):
        auth.authenticate(f"Bearer {k.full}", "2.2.2.2")


def test_lockout_after_many_failures():
    t = FailureThrottle(cooldown=0, lockout_after=3, window=60, lockout=100)
    for _ in range(3):
        t.record_failure("ip")
    assert t.retry_after("ip") > 90


# ---- request sanitising ----
def test_sanitize_allowlist_and_caps(settings):
    body = {"model": "cheap/model", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 99999,
            "models": ["expensive/model"], "provider": {"order": ["x"]}, "plugins": [{}], "n": 5,
            "reasoning": {"effort": "high", "max_tokens": 100000}}
    clean, model, _ = orx.sanitize(body, settings, make_catalog())
    assert model is not None and clean["max_tokens"] == 1000 and clean["n"] == 1
    assert "models" not in clean and "provider" not in clean and "plugins" not in clean
    assert clean["reasoning"] == {"effort": "high"}


@pytest.mark.parametrize("model", ["other/model", "cheap/model:online"])
def test_sanitize_rejects_unlisted_models(settings, model):
    with pytest.raises(orx.ProxyError) as e:
        orx.sanitize({"model": model, "messages": [{"role": "user", "content": "x"}]}, settings, make_catalog())
    assert e.value.status == 403


def test_sanitize_rejects_non_https_image(settings):
    msg = {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "http://169.254.169.254/x"}}]}
    with pytest.raises(orx.ProxyError):
        orx.sanitize({"model": "cheap/model", "messages": [msg]}, settings, make_catalog())


def test_budget(db, settings):
    db.record_usage("kid", 10, 0.9)
    orx.check_budget(db, settings, "kid", 0.05)
    with pytest.raises(orx.ProxyError):
        orx.check_budget(db, settings, "kid", 0.2)


def test_upstream_errors_are_generic():
    assert orx.upstream_error(401).status == 502
    assert "credit" not in orx.upstream_error(402).message.lower()


# ---- logging ----
def test_redacting_filter_scrubs_everything(settings):
    f = RedactingFilter([settings.openrouter_api_key.get_secret_value(), settings.admin_token.get_secret_value()])
    rec = logging.LogRecord("x", logging.ERROR, "", 0, "key=%s auth=%s admin=%s", (
        "ork_abcdefghijk_" + "z" * 43, "Bearer sk-or-v1-supersecretvalue", "a" * 40), None)
    f.filter(rec)
    out = rec.getMessage()
    assert "ork_abc" not in out and "supersecret" not in out and "a" * 40 not in out
    try:
        raise RuntimeError("boom sk-or-v1-supersecretvalue")
    except RuntimeError:
        import sys
        rec2 = logging.LogRecord("x", logging.ERROR, "", 0, "fail", None, sys.exc_info())
    f.filter(rec2)
    assert "supersecret" not in rec2.exc_text

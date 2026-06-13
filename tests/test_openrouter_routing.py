"""OpenRouter model routing through the claude-agent-sdk harness.

When the user's Anthropic balance is unavailable, the model picker also offers
OpenRouter-hosted models (DeepSeek/GPT/Gemini/Grok/Qwen). They run through the
*same* SDK runtime by pointing the bundled ``claude`` CLI at OpenRouter's
Anthropic-compatible endpoint.

Critical, proven facts these tests lock in:
- The base URL must be ``https://openrouter.ai/api`` (the CLI appends
  ``/v1/messages`` itself; ``/api/v1`` would double to ``/api/v1/v1/messages``
  → 404, which the CLI mis-reports as "model may not exist").
- The OpenRouter key is passed as ``ANTHROPIC_AUTH_TOKEN`` (Bearer).
- Claude turns are left completely unchanged (no env overrides).
"""

import pytest

from api import claude_harness as ch


@pytest.fixture(autouse=True)
def _isolated_store(tmp_path, monkeypatch):
    """Point the managed-model store at a temp file so every test starts from
    seeded defaults and never reads/writes the real ~/.hermes/webui/models.json."""
    monkeypatch.setattr(ch, "_MODELS_STORE", tmp_path / "models.json")


# ── is_openrouter_model ───────────────────────────────────────────────────────

def test_claude_ids_are_not_openrouter():
    assert ch.is_openrouter_model("claude-sonnet-4-6") is False
    assert ch.is_openrouter_model("claude-opus-4-8") is False


def test_bare_cli_aliases_are_not_openrouter():
    for alias in ("opus", "sonnet", "haiku"):
        assert ch.is_openrouter_model(alias) is False


def test_empty_or_none_is_not_openrouter():
    assert ch.is_openrouter_model("") is False
    assert ch.is_openrouter_model(None) is False


def test_curated_slug_is_openrouter():
    assert ch.is_openrouter_model("deepseek/deepseek-v4-flash") is True
    assert ch.is_openrouter_model("openai/gpt-5.1") is True


def test_arbitrary_provider_slash_model_is_openrouter():
    # Anything provider/model shaped that isn't Claude routes via OpenRouter.
    assert ch.is_openrouter_model("some-vendor/some-model") is True


# ── resolve_model_routing ─────────────────────────────────────────────────────

def test_openrouter_slug_with_key_routes_to_openrouter(monkeypatch):
    monkeypatch.setattr(ch, "_openrouter_api_key", lambda: "sk-or-v1-test")
    model, env = ch.resolve_model_routing("deepseek/deepseek-v4-flash")
    assert model == "deepseek/deepseek-v4-flash"          # raw slug passes through
    assert env is not None
    assert env["ANTHROPIC_BASE_URL"] == "https://openrouter.ai/api"
    assert env["ANTHROPIC_AUTH_TOKEN"] == "sk-or-v1-test"
    # A stray Anthropic API key must not shadow the OpenRouter token.
    assert env.get("ANTHROPIC_API_KEY", "") == ""


def test_claude_model_is_never_routed_to_openrouter(monkeypatch):
    monkeypatch.setattr(ch, "_openrouter_api_key", lambda: "sk-or-v1-test")
    model, env = ch.resolve_model_routing("claude-sonnet-4-6")
    assert model == "claude-sonnet-4-6"
    assert env is None                                     # Claude path untouched


def test_openrouter_slug_without_key_falls_back_to_claude_default(monkeypatch):
    monkeypatch.setattr(ch, "_openrouter_api_key", lambda: "")
    model, env = ch.resolve_model_routing("deepseek/deepseek-v4-flash")
    assert model == ch.DEFAULT_MODEL                       # coerced to Claude default
    assert env is None


# ── available_models_catalog ──────────────────────────────────────────────────

def test_catalog_includes_openrouter_group_when_key_present(monkeypatch):
    monkeypatch.setattr(ch, "_openrouter_api_key", lambda: "sk-or-v1-test")
    catalog = ch.available_models_catalog()
    providers = [g["provider"] for g in catalog["groups"]]
    assert "Claude" in providers
    assert "OpenRouter" in providers
    or_group = next(g for g in catalog["groups"] if g["provider"] == "OpenRouter")
    ids = [m["id"] for m in or_group["models"]]
    assert "deepseek/deepseek-v4-flash" in ids


def test_catalog_is_claude_only_without_key(monkeypatch):
    monkeypatch.setattr(ch, "_openrouter_api_key", lambda: "")
    catalog = ch.available_models_catalog()
    providers = [g["provider"] for g in catalog["groups"]]
    assert providers == ["Claude"]


def test_default_model_stays_claude_even_with_openrouter(monkeypatch):
    # User chose: new chats keep the Claude default; OpenRouter is opt-in per chat.
    monkeypatch.setattr(ch, "_openrouter_api_key", lambda: "sk-or-v1-test")
    catalog = ch.available_models_catalog()
    assert catalog["default_model"].startswith("claude-")


# ── curated set invariants ────────────────────────────────────────────────────

def test_base_url_is_api_root_not_v1():
    # Guards the exact bug that cost an hour: /api, never /api/v1.
    assert ch.OPENROUTER_BASE_URL == "https://openrouter.ai/api"
    assert not ch.OPENROUTER_BASE_URL.endswith("/v1")


def test_curated_models_are_provider_slash_model_and_v4_flash_first():
    assert ch.OPENROUTER_MODELS[0]["id"] == "deepseek/deepseek-v4-flash"
    for m in ch.OPENROUTER_MODELS:
        assert "/" in m["id"], f"{m['id']} is not a provider/model slug"
        assert m["label"]


# ── Fable 5 (Anthropic's latest, in the Claude group) ─────────────────────────

def test_fable5_is_in_claude_catalog_group(monkeypatch):
    monkeypatch.setattr(ch, "_openrouter_api_key", lambda: "")
    catalog = ch.available_models_catalog()
    claude_group = next(g for g in catalog["groups"] if g["provider"] == "Claude")
    by_id = {m["id"]: m["label"] for m in claude_group["models"]}
    assert "claude-fable-5" in by_id
    assert by_id["claude-fable-5"] == "Fable 5"


def test_fable5_leads_the_claude_group():
    # Latest flagship shows first in the dropdown.
    assert ch.CLAUDE_MODELS[0] == "claude-fable-5"


def test_fable5_routes_through_normal_claude_path():
    # It's a claude-* id → never OpenRouter, passes coercion unchanged.
    assert ch.is_openrouter_model("claude-fable-5") is False
    assert ch.coerce_model("claude-fable-5") == "claude-fable-5"


# ── self-service manage (add / remove from the managed store) ─────────────────

def test_manage_add_then_present_in_catalog(monkeypatch):
    monkeypatch.setattr(ch, "_openrouter_api_key", lambda: "sk-or-v1-test")
    assert ch.manage_model("add", "openrouter", "openai/gpt-5-codex", "GPT-5 Codex")["ok"]
    org = next(g for g in ch.available_models_catalog()["groups"] if g["provider"] == "OpenRouter")
    assert "openai/gpt-5-codex" in [m["id"] for m in org["models"]]


def test_manage_remove_drops_from_catalog(monkeypatch):
    monkeypatch.setattr(ch, "_openrouter_api_key", lambda: "sk-or-v1-test")
    ch.manage_model("remove", "openrouter", "openai/gpt-5.1")
    org = next(g for g in ch.available_models_catalog()["groups"] if g["provider"] == "OpenRouter")
    assert "openai/gpt-5.1" not in [m["id"] for m in org["models"]]


def test_manage_add_is_idempotent():
    ch.manage_model("add", "openrouter", "vendor/x", "X")
    ch.manage_model("add", "openrouter", "vendor/x", "X")
    store = ch._load_managed_models()
    assert sum(1 for m in store["openrouter"] if m["id"] == "vendor/x") == 1


def test_manage_can_remove_a_claude_model():
    ch.manage_model("remove", "claude", "claude-haiku-4-5-20251001")
    cg = next(g for g in ch.available_models_catalog()["groups"] if g["provider"] == "Claude")
    assert "claude-haiku-4-5-20251001" not in [m["id"] for m in cg["models"]]


def test_manage_add_auto_labels_from_slug():
    ch.manage_model("add", "openrouter", "openai/gpt-5-image-mini")  # no label given
    m = next(x for x in ch._load_managed_models()["openrouter"] if x["id"] == "openai/gpt-5-image-mini")
    assert m["label"].strip()  # derived, non-empty


def test_manage_rejects_bad_action_and_empty_id():
    assert ch.manage_model("frobnicate", "openrouter", "a/b")["ok"] is False
    assert ch.manage_model("add", "openrouter", "")["ok"] is False


def test_default_model_never_points_at_a_removed_model(monkeypatch):
    monkeypatch.setattr(ch, "_openrouter_api_key", lambda: "")
    ch.manage_model("remove", "claude", ch.DEFAULT_MODEL)
    catalog = ch.available_models_catalog()
    claude_ids = [m["id"] for g in catalog["groups"] if g["provider"] == "Claude" for m in g["models"]]
    assert catalog["default_model"] in claude_ids


def test_added_openrouter_model_routes(monkeypatch):
    monkeypatch.setattr(ch, "_openrouter_api_key", lambda: "sk-or-v1-test")
    ch.manage_model("add", "openrouter", "openai/gpt-5-codex", "GPT-5 Codex")
    assert ch.is_openrouter_model("openai/gpt-5-codex") is True
    model, env = ch.resolve_model_routing("openai/gpt-5-codex")
    assert model == "openai/gpt-5-codex"
    assert env and env["ANTHROPIC_BASE_URL"] == "https://openrouter.ai/api"

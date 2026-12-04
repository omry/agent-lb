from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256


@dataclass(frozen=True, slots=True)
class AnthropicCompatImportDefaults:
    email: str
    alias: str
    plan_type: str
    account_id_seed: str

    def identity_for(self, api_key: str) -> tuple[str, str]:
        tag = sha256(api_key.encode()).hexdigest()[:8]
        local, domain = self.email.split("@", 1)
        return f"{local}+{tag}@{domain}", f"{self.account_id_seed}_{tag}"


@dataclass(frozen=True, slots=True)
class AnthropicCompatProfile:
    provider_name: str
    model_prefixes: tuple[str, ...]
    messages_quota_key: str | None
    messages_thinking_quota_key: str | None
    count_tokens_quota_key: str
    sticky_prefix: str
    label: str
    no_available_accounts_code: str
    quota_cooldown_code: str
    other_provider_routing_message: str
    upstream_settings_attr: str | None
    default_probe_model: str
    upstream_base_url: str | None = None
    import_defaults: AnthropicCompatImportDefaults | None = None

    supports_upstream_count_tokens: bool = True

    supports_oauth_bundle_import: bool = False

    serves_openai_chat: bool = False

    listed_models: tuple[str, ...] = ()

    @property
    def supports_api_key_import(self) -> bool:
        return self.import_defaults is not None

    def quota_key(self, *, is_thinking: bool) -> str | None:
        if is_thinking:
            return self.messages_thinking_quota_key
        return self.messages_quota_key


ANTHROPIC_COMPAT_PROFILES: tuple[AnthropicCompatProfile, ...] = (
    AnthropicCompatProfile(
        provider_name="anthropic",
        model_prefixes=(),
        messages_quota_key=None,
        messages_thinking_quota_key=None,
        count_tokens_quota_key="anthropic_count_tokens",
        sticky_prefix="claude",
        label="Anthropic",
        no_available_accounts_code="no_available_anthropic_accounts",
        quota_cooldown_code="anthropic_quota_cooldown",
        other_provider_routing_message="OpenAI accounts are not eligible for Claude routing.",
        upstream_settings_attr="anthropic_upstream_base_url",
        default_probe_model="claude-haiku-5-5",
    ),
    AnthropicCompatProfile(
        provider_name="glm",
        model_prefixes=("glm-",),
        messages_quota_key="glm_coding",
        messages_thinking_quota_key="glm_coding_thinking",
        count_tokens_quota_key="glm_count_tokens",
        sticky_prefix="glm",
        label="GLM",
        no_available_accounts_code="no_available_glm_accounts",
        quota_cooldown_code="glm_quota_cooldown",
        other_provider_routing_message="OpenAI and Anthropic accounts are not eligible for GLM routing.",
        upstream_settings_attr="glm_anthropic_upstream_base_url",
        default_probe_model="glm-5.2",
        import_defaults=AnthropicCompatImportDefaults(
            email="glm@z.ai",
            alias="GLM Coding Plan",
            plan_type="glm-coding",
            account_id_seed="zai_glm_coding",
        ),
    ),
    AnthropicCompatProfile(
        provider_name="kimi",
        model_prefixes=("kimi-", "k3"),
        messages_quota_key="kimi_coding",
        messages_thinking_quota_key="kimi_coding_thinking",
        count_tokens_quota_key="kimi_count_tokens",
        sticky_prefix="kimi",
        label="Kimi",
        no_available_accounts_code="no_available_kimi_accounts",
        quota_cooldown_code="kimi_quota_cooldown",
        other_provider_routing_message="OpenAI and Anthropic accounts are not eligible for Kimi routing.",
        upstream_settings_attr="kimi_anthropic_upstream_base_url",
        default_probe_model="kimi-for-coding",
        import_defaults=AnthropicCompatImportDefaults(
            email="kimi@moonshot.ai",
            alias="Kimi Coding Plan",
            plan_type="kimi-coding",
            account_id_seed="kimi_coding",
        ),
        supports_upstream_count_tokens=False,
        supports_oauth_bundle_import=True,
        serves_openai_chat=True,
        listed_models=("kimi-for-coding",),
    ),
    AnthropicCompatProfile(
        provider_name="openrouter",
        model_prefixes=(),
        messages_quota_key="openrouter_credits",
        messages_thinking_quota_key="openrouter_credits",
        count_tokens_quota_key="openrouter_count_tokens",
        sticky_prefix="openrouter",
        label="OpenRouter",
        no_available_accounts_code="no_available_openrouter_accounts",
        quota_cooldown_code="openrouter_quota_cooldown",
        other_provider_routing_message="Subscription accounts are not eligible for OpenRouter routing.",
        upstream_settings_attr=None,
        upstream_base_url="https://openrouter.ai/api",
        default_probe_model="openai/gpt-5.6-sol",
        import_defaults=AnthropicCompatImportDefaults(
            email="openrouter@openrouter.ai",
            alias="OpenRouter",
            plan_type="openrouter",
            account_id_seed="openrouter",
        ),
        supports_upstream_count_tokens=False,
        serves_openai_chat=True,
    ),
    AnthropicCompatProfile(
        provider_name="abliteration",
        model_prefixes=("abliterated-",),
        messages_quota_key="abliteration",
        messages_thinking_quota_key="abliteration_thinking",
        count_tokens_quota_key="abliteration_count_tokens",
        sticky_prefix="abliteration",
        label="Abliteration",
        no_available_accounts_code="no_available_abliteration_accounts",
        quota_cooldown_code="abliteration_quota_cooldown",
        other_provider_routing_message="OpenAI and Anthropic accounts are not eligible for Abliteration routing.",
        upstream_settings_attr="abliteration_anthropic_upstream_base_url",
        default_probe_model="abliterated-model-large-v2",
        import_defaults=AnthropicCompatImportDefaults(
            email="abliteration@abliteration.ai",
            alias="Abliteration",
            plan_type="abliteration",
            account_id_seed="abliteration",
        ),
        supports_upstream_count_tokens=True,
        serves_openai_chat=True,
        listed_models=(
            "abliterated-model-large-v2",
            "abliterated-model-large-flash",
            "abliterated-model",
        ),
    ),
)

_PROFILES_BY_PROVIDER = {profile.provider_name: profile for profile in ANTHROPIC_COMPAT_PROFILES}


def get_anthropic_compat_profile(provider_name: str) -> AnthropicCompatProfile:
    try:
        return _PROFILES_BY_PROVIDER[provider_name]
    except KeyError as exc:
        raise ValueError(f"Unsupported Anthropic-compatible provider: {provider_name}") from exc


def provider_name_for_anthropic_model(model: str) -> str:
    from app.core.providers.openrouter import is_deepseek_model

    if is_deepseek_model(model):
        return "openrouter"
    normalized = model.strip().lower()
    for profile in ANTHROPIC_COMPAT_PROFILES:
        if profile.model_prefixes and normalized.startswith(profile.model_prefixes):
            return profile.provider_name
    return "anthropic"


def routes_openai_chat(model: str) -> bool:
    return get_anthropic_compat_profile(provider_name_for_anthropic_model(model)).serves_openai_chat

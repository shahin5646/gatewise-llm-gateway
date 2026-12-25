"""Simple, readable model routing (RTE-05, RTE-08)."""

import re

from app.config import Settings
from app.db.models import Team
from app.providers.adapter import PINNED_MODELS, resolve_provider_spec

_COMPLEX_SIGNAL_RE = re.compile(
    r"\b(?:dispute|fraud|refund|legal|chargeback|compare|explain\s+why|"
    r"bibad|protorona|ferot|keno|tulona|bujhai|obhijog)\b|"
    r"(?:বিবাদ|প্রতারণা|ফেরত|কেন|তুলনা|অভিযোগ)",
    re.IGNORECASE,
)


def _is_model_allowed(model_name: str, team: Team) -> bool:
    spec = PINNED_MODELS.get(model_name)
    return (
        spec is not None
        and spec.pinned_model in team.allowed_models
        and spec.provider in team.allowed_providers
    )


def route_model(
    requested_model: str,
    messages: list[dict[str, str]],
    team: Team,
    settings: Settings,
    *,
    injection_verdict: str = "clean",
    require_json: bool = False,
) -> str:
    """Choose cheap or strong for auto, or validate a named model (RTE-05, RTE-08)."""
    if requested_model != "auto":
        return resolve_provider_spec(requested_model, team).pinned_model

    cheap_ok = _is_model_allowed(settings.cheap_model, team)
    strong_ok = _is_model_allowed(settings.strong_model, team)
    if cheap_ok and not strong_ok:
        return settings.cheap_model
    if strong_ok and not cheap_ok:
        return settings.strong_model
    if not cheap_ok and not strong_ok:
        return resolve_provider_spec("auto", team).pinned_model

    # RTE-05: route to strong whenever unsure.
    total_chars = sum(len(m.get("content", "")) for m in messages)
    last_user = next(
        (m.get("content", "") for m in reversed(messages) if m.get("role") == "user"),
        "",
    )
    if (
        injection_verdict != "clean"
        or require_json
        or len(messages) > 2
        or total_chars > 240
        or _COMPLEX_SIGNAL_RE.search(last_user) is not None
    ):
        return settings.strong_model
    return settings.cheap_model

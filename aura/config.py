"""Configuration for Aura — Nebius Edition.

The inference core calls the Nebius Token Factory API directly
(OpenAI-compatible). No third-party router is involved. Keys come only
from environment variables and are never stored in the repository.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Optional

# Official Nebius Token Factory endpoint (OpenAI-compatible).
DEFAULT_BASE_URL = "https://api.tokenfactory.nebius.com/v1"
# NVIDIA Nemotron model served by Token Factory. Model IDs are
# case-sensitive; verify the exact ID in the Token Factory console or
# via GET /v1/models for your account, and override with MODEL if needed.
DEFAULT_MODEL = "nvidia/Nemotron-3.5-Super-VL"

BASE_DIR = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class Config:
    provider: str
    api_key: Optional[str]
    base_url: str
    model: str
    tavily_api_key: Optional[str]
    data_file: Path
    port: int
    accelerator_enabled: bool = True
    accelerator_max_parallel: int = 4
    search_cache_ttl_s: float = 300.0
    search_cache_max_entries: int = 128

    @property
    def search_provider(self) -> str:
        return "tavily" if self.tavily_api_key else "duckduckgo"

    def public_health(self) -> dict:
        """Health payload that never contains a key value."""
        return {
            "ok": True,
            "provider": self.provider,
            "model": self.model,
            "base_url": self.base_url,
            "api_key_set": bool(self.api_key),
            "search_provider": self.search_provider,
            "accelerator": {
                "enabled": self.accelerator_enabled,
                "max_parallel": self.accelerator_max_parallel,
                "search_cache_ttl_s": self.search_cache_ttl_s,
                "search_cache_max_entries": self.search_cache_max_entries,
            },
        }


def load_config(env: Optional[Mapping[str, str]] = None) -> Config:
    env = os.environ if env is None else env
    api_key = (env.get("NEBIUS_API_KEY") or env.get("API_KEY") or "").strip() or None
    base_url = (env.get("NEBIUS_BASE_URL") or env.get("BASE_URL") or DEFAULT_BASE_URL).rstrip("/")
    model = (env.get("MODEL") or DEFAULT_MODEL).strip()
    tavily = (env.get("TAVILY_API_KEY") or "").strip() or None
    data_file = Path(env.get("DATA_FILE") or (BASE_DIR / "data.json"))
    try:
        port = int(env.get("PORT") or "8000")
    except ValueError:
        port = 8000
    # Accelerator mode: parallel read-only subagents + search cache.
    accel_raw = (env.get("AURA_ACCELERATOR") or "1").strip().lower()
    accelerator_enabled = accel_raw not in ("0", "false", "no", "off")
    try:
        max_parallel = int(env.get("AURA_ACCELERATOR_MAX_PARALLEL") or "4")
    except ValueError:
        max_parallel = 4
    try:
        cache_ttl = float(env.get("AURA_SEARCH_CACHE_TTL_S") or "300")
    except ValueError:
        cache_ttl = 300.0
    try:
        cache_entries = int(env.get("AURA_SEARCH_CACHE_MAX_ENTRIES") or "128")
    except ValueError:
        cache_entries = 128
    return Config(
        provider="nebius-token-factory",
        api_key=api_key,
        base_url=base_url,
        model=model,
        tavily_api_key=tavily,
        data_file=data_file,
        port=port,
        accelerator_enabled=accelerator_enabled,
        accelerator_max_parallel=max(1, min(8, max_parallel)),
        search_cache_ttl_s=max(0.0, min(3600.0, cache_ttl)),
        search_cache_max_entries=max(1, min(1024, cache_entries)),
    )

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from aura.config import DEFAULT_BASE_URL, DEFAULT_MODEL, load_config


class ConfigTests(unittest.TestCase):
    def test_defaults_are_nebius_token_factory_and_nemotron(self):
        cfg = load_config({})
        self.assertEqual(cfg.provider, "nebius-token-factory")
        self.assertEqual(cfg.base_url, "https://api.tokenfactory.nebius.com/v1")
        self.assertEqual(cfg.base_url, DEFAULT_BASE_URL)
        self.assertIn("Nemotron", cfg.model)
        self.assertEqual(cfg.model, DEFAULT_MODEL)
        self.assertIsNone(cfg.api_key)
        self.assertEqual(cfg.search_provider, "duckduckgo")

    def test_key_from_nebius_env_and_never_exposed(self):
        cfg = load_config({"NEBIUS_API_KEY": "test-key-value", "TAVILY_API_KEY": "tv"})
        self.assertEqual(cfg.api_key, "test-key-value")
        self.assertEqual(cfg.search_provider, "tavily")
        health = cfg.public_health()
        self.assertTrue(health["api_key_set"])
        self.assertNotIn("test-key-value", str(health))
        self.assertNotIn("tv", str(health.values()))

    def test_overrides_and_trailing_slash(self):
        cfg = load_config(
            {
                "API_KEY": "fallback",
                "NEBIUS_BASE_URL": "https://api.tokenfactory.nebius.com/v1/",
                "MODEL": "nvidia/nemotron-3-super-120b-a12b",
                "PORT": "9000",
            }
        )
        self.assertEqual(cfg.api_key, "fallback")
        self.assertEqual(cfg.base_url, "https://api.tokenfactory.nebius.com/v1")
        self.assertEqual(cfg.model, "nvidia/nemotron-3-super-120b-a12b")
        self.assertEqual(cfg.port, 9000)

    def test_blank_key_is_none_and_bad_port_defaults(self):
        cfg = load_config({"NEBIUS_API_KEY": "  ", "PORT": "abc"})
        self.assertIsNone(cfg.api_key)
        self.assertEqual(cfg.port, 8000)


if __name__ == "__main__":
    unittest.main()

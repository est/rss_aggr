import tempfile
import unittest
from pathlib import Path

from src.config import load_config, validate_config


class ConfigValidationTests(unittest.TestCase):
    def test_real_config_is_valid(self):
        config = load_config("config.toml")
        self.assertIn("fetch", config)
        self.assertIn("filter", config)

    def test_rejects_wrong_types_and_ranges(self):
        cases = [
            {"fetch": {"full_text_mode": "sometimes"}},
            {"fetch": {"keep_days": 0}},
            {"fetch": {"keep_days": "14"}},
            {"filter": {"quality_filter": "yes"}},
            {"filter": {"skip_titles": "weekly"}},
            {"filter": {"skip_title_patterns": "weekly"}},
            {"filter": {"skip_title_patterns": ["("]}},
            {"filter": {"template_feed_filter": "yes"}},
            {"filter": {"template_feed_min_articles": -1}},
            {"filter": {"template_feed_min_ratio": 1.5}},
            {"filter": {"template_feed_after": "2"}},
            {"limits": {"max_workers": 0}},
            {"limits": {"max_backlog": -1}},
            {"ai": {"enabled": 1}},
            {"category": [{"name": 123}]},
        ]
        for config in cases:
            with self.subTest(config=config):
                with self.assertRaises(ValueError):
                    validate_config(config)

    def test_load_config_reads_toml(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            path.write_text(
                "[fetch]\nkeep_days = 14\n[filter]\nquality_filter = true\n",
                encoding="utf-8",
            )
            config = load_config(path)
            self.assertEqual(config["fetch"]["keep_days"], 14)


if __name__ == "__main__":
    unittest.main()

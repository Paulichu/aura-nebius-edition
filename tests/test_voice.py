"""Voice profiles: female/male, browser-only, heuristic pick."""
import unittest

from aura.voice import (
    clamp_voice_settings,
    get_profile,
    lang_tag,
    pick_voice,
    public_voice_info,
    voice_gender_hint,
)

VOICES = [
    {"name": "Microsoft Agnieszka - Polish (Poland)", "lang": "pl-PL"},
    {"name": "Microsoft Marek - Polish (Poland)", "lang": "pl-PL"},
    {"name": "Microsoft Zira - English (United States)", "lang": "en-US", "default": True},
    {"name": "Microsoft David - English (United States)", "lang": "en-US"},
    {"name": "Google Deutsch", "lang": "de-DE"},
    {"name": "Microsoft Katja - German (Germany)", "lang": "de-DE"},
    {"name": "Microsoft Stefan - German (Germany)", "lang": "de-DE"},
]


class VoiceProfileTests(unittest.TestCase):
    def test_two_profiles_female_and_male(self):
        info = public_voice_info()
        ids = [p["id"] for p in info["profiles"]]
        self.assertEqual(ids, ["female", "male"])
        self.assertFalse(info["server_audio"])
        self.assertIn("browser", info["engine"])

    def test_profile_defaults_differ(self):
        female, male = get_profile("female"), get_profile("male")
        self.assertGreater(female["pitch"], male["pitch"])
        self.assertEqual(get_profile("nonsense")["id"], "female")

    def test_lang_tags(self):
        self.assertEqual(lang_tag("pl"), "pl-PL")
        self.assertEqual(lang_tag("de"), "de-DE")
        self.assertEqual(lang_tag("xx"), "en-US")


class GenderHintTests(unittest.TestCase):
    def test_names(self):
        self.assertEqual(voice_gender_hint("Microsoft Agnieszka"), "female")
        self.assertEqual(voice_gender_hint("Microsoft Marek"), "male")
        self.assertEqual(voice_gender_hint("Samantha"), "female")
        self.assertEqual(voice_gender_hint("Daniel"), "male")
        self.assertEqual(voice_gender_hint("Katja"), "female")
        self.assertEqual(voice_gender_hint("Stefan"), "male")

    def test_keywords_female_before_male(self):
        # "female" contains "male" — must not flip.
        self.assertEqual(voice_gender_hint("English Female Voice"), "female")
        self.assertEqual(voice_gender_hint("English Male Voice"), "male")

    def test_unknown_is_none_not_a_guess(self):
        self.assertIsNone(voice_gender_hint("Google Deutsch"))
        self.assertIsNone(voice_gender_hint(""))


class PickVoiceTests(unittest.TestCase):
    def test_polish_female_and_male(self):
        self.assertIn("Agnieszka", pick_voice(VOICES, "female", "pl")["name"])
        self.assertIn("Marek", pick_voice(VOICES, "male", "pl")["name"])

    def test_english_and_german(self):
        self.assertIn("Zira", pick_voice(VOICES, "female", "en")["name"])
        self.assertIn("David", pick_voice(VOICES, "male", "en")["name"])
        self.assertIn("Katja", pick_voice(VOICES, "female", "de")["name"])
        self.assertIn("Stefan", pick_voice(VOICES, "male", "de")["name"])

    def test_language_beats_gender(self):
        # Only a Polish male voice installed: female profile in Polish
        # still gets the Polish voice, honestly hinted male.
        picked = pick_voice([VOICES[1], VOICES[2]], "female", "pl")
        self.assertIn("Marek", picked["name"])
        self.assertEqual(picked["gender_hint"], "male")

    def test_no_voices_is_none(self):
        self.assertIsNone(pick_voice([], "female", "pl"))

    def test_clamp_settings(self):
        self.assertEqual(clamp_voice_settings(9, 0.1), {"pitch": 2.0, "rate": 0.5})
        self.assertEqual(clamp_voice_settings("x", None), {"pitch": 1.0, "rate": 1.0})


if __name__ == "__main__":
    unittest.main()

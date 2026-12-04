import unittest

import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "server"))
import bookcast


class CastReadinessTests(unittest.TestCase):
    def test_profiled_character_alias_is_not_reported_as_unvoiced(self):
        book = {
            "cast": {
                "katniss_everdeen": {
                    "name": "Katniss Everdeen",
                    "aliases": ["Katniss"],
                    "profile": "sophie",
                },
            },
            "segments": [
                {"id": f"ch1.{i}", "chapter": 1, "text": "line",
                 "speaker": speaker}
                for i, speaker in enumerate(
                    ["katniss"] * 5 + ["katniss_everdeen"] * 5
                    + ["peeta"] * 10, start=1)
            ],
        }

        readiness = bookcast.cast_readiness(book)

        self.assertEqual(readiness["missing_profile"], ["peeta"])
        self.assertEqual(readiness["cast_stats"]["katniss_everdeen"]["count"], 10)
        self.assertEqual(readiness["cast_stats"]["peeta"]["count"], 10)


if __name__ == "__main__":
    unittest.main()

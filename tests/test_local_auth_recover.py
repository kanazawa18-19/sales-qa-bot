import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from local_auth_recover import decide, seconds

SECRET_AT = "2026-12-25T00:00:00Z"
NOW = seconds("2026-12-25T01:00:00Z")


def runs(*conclusions):
    """新しい順に渡す。"""
    return [{"status": "in_progress" if c is None else "completed", "conclusion": c,
             "created_at": f"2026-12-25T00:{50 - i * 5:02d}:00Z"} for i, c in enumerate(conclusions)]


class DecideTest(unittest.TestCase):
    def check(self, expected, items, secret=SECRET_AT, last=None):
        self.assertEqual(decide(items, secret, last, NOW), expected)

    def test_二回続けて失敗したら復旧する(self):
        self.check("recover", runs("failure", "failure", "success"))
        self.check("recover", runs(None, "failure", "failure"))
        self.check("recover", runs("cancelled", "failure", "failure"))

    def test_一回だけの失敗や成功後は触らない(self):
        self.check("healthy", runs("failure", "success"))
        self.check("healthy", runs("success", "failure", "failure"))
        self.check("healthy", runs("failure"))
        self.check("healthy", [])

    def test_上書き前の失敗は数えない(self):
        self.check("healthy", runs("failure", "failure"), secret="2026-12-25T00:48:00Z")

    def test_復旧に失敗した後は六時間待つ(self):
        self.check("cooldown", runs("failure", "failure"), last=NOW - 3600)
        self.check("recover", runs("failure", "failure"), last=NOW - 6 * 3600)


if __name__ == "__main__":
    unittest.main()

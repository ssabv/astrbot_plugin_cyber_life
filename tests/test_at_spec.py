import unittest

from core.at_spec import parse_at_user, portrait_match


class AtSpecTests(unittest.TestCase):
    def test_short_and_full_portrait_match(self):
        self.assertTrue(portrait_match("tb.1.69612544", "tb.1.69612544.abcDEF"))
        self.assertTrue(portrait_match("tb.1.69612544.abcDEF", "tb.1.69612544"))
        self.assertTrue(portrait_match("tb.1.14b56b0", "tb.1.14b56b0.a3fKiW4"))
        self.assertFalse(portrait_match("tb.1.14b56b0", "tb.1.69612544"))
        self.assertFalse(portrait_match("tb.1.14b56b0", "tb.1.14b56b01.abc"))

    def test_homepage_numeric_id_becomes_uid(self):
        spec = parse_at_user("邪恶大肥鱼|portrait:tb.1.5859951042")
        self.assertEqual(spec["uid"], "5859951042")
        self.assertEqual(spec["portrait"], "")

    def test_short_numeric_portrait_stays_portrait(self):
        spec = parse_at_user("邪恶大肥鱼|portrait:tb.1.69612544")
        self.assertEqual(spec["portrait"], "tb.1.69612544")
        self.assertEqual(spec["uid"], "")

    def test_avatar_url_paste(self):
        spec = parse_at_user(
            "邪恶大肥鱼|portrait:https://himg.bdimg.com/sys/portrait/item/tb.1.69612544.abc.jpg?t=1")
        self.assertEqual(spec["portrait"], "tb.1.69612544.abc")


if __name__ == "__main__":
    unittest.main()

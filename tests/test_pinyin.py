import unittest

from manina import pinyin


def token(text, left, top=0.645):
    return {
        "text": text,
        "left": left,
        "top": top,
        "right": left + 0.05,
        "bottom": top + 0.03,
    }


KEYS = [token(k, 0.04 + 0.1 * i, 0.702) for i, k in enumerate("qWertyUiop")]


class Pinyin(unittest.TestCase):
    def test_runs_split_languages_and_drop_what_no_key_makes(self):
        pieces, dropped = pinyin.runs("我在北邮学习 AI，hello 世界！😀")
        self.assertEqual(
            pieces,
            [
                ("han", "我在北邮学习"),
                ("plain", " "),
                ("latin", "AI"),
                ("plain", ","),
                ("latin", "hello"),
                ("plain", " "),
                ("han", "世界"),
                ("plain", "!"),
            ],
        )
        self.assertEqual(dropped, ["😀"])

    def test_long_runs_are_keyed_in_pieces(self):
        pieces, _ = pinyin.runs("一" * (pinyin.PIECES + 3))
        self.assertEqual([len(p) for _, p in pieces], [pinyin.PIECES, 3])

    def test_letters(self):
        self.assertEqual(pinyin.letters("明天见"), "mingtianjian")
        self.assertEqual(pinyin.letters("绿色女生"), "lvsenvsheng")

    def test_keyboard_language(self):
        self.assertEqual(pinyin.keyboard([*KEYS, token("空格", 0.46, 0.88)]), "pinyin")
        self.assertEqual(pinyin.keyboard([*KEYS, token("拼", 0.69, 0.895)]), "pinyin")
        self.assertEqual(
            pinyin.keyboard([*KEYS, token("Space", 0.45, 0.885)]), "english"
        )
        self.assertEqual(pinyin.keyboard([*KEYS, token("空白", 0.45, 0.885)]), "other")
        self.assertIsNone(pinyin.keyboard([token("备忘录", 0.1, 0.1)]))

    def test_candidates_are_the_line_above_the_keys(self):
        tokens = [
            token("nihao", 0.06, 0.138),  # the field
            token("格式", 0.05, 0.581),  # the app's toolbar
            token("你号", 0.51),
            token("你好", 0.02),
            token("v", 0.93),  # the bar's chevron
            *KEYS,
        ]
        self.assertEqual(
            [c["text"] for c in pinyin.candidates(tokens)], ["你好", "你号"]
        )
        self.assertEqual(pinyin.candidates([token("你好", 0.02)]), [])  # no keyboard

    def test_choose_takes_the_longest_start_of_what_is_wanted(self):
        bar = [
            token("明", 0.02),
            token("明天", 0.2),
            token("名", 0.4),
            token("明天见面", 0.6),
        ]
        index, found = pinyin.choose(bar, "明天见")
        self.assertEqual((index, found["text"]), (1, "明天"))
        self.assertIsNone(pinyin.choose(bar, "后天"))


if __name__ == "__main__":
    unittest.main()

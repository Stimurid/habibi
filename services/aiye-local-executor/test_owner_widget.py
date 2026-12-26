import unittest

import owner_widget as w

Q = {"cards": [
    {"id": "captcha:qwen_web", "kind": "captcha", "title": "Qwen web", "age_s": 240, "do": "Реши капчу", "why": "x", "severity": "blocks_work", "open": {"type": "window", "match": "qwen-chrome"}},
    {"id": "alert:x", "kind": "alert", "title": "Хаб", "age_s": 4000, "do": "заказ", "severity": "attention", "state": "still_broken"},
    {"id": "login:a", "kind": "login", "title": "A", "age_s": 30, "do": "войди", "severity": "blocks_work"},
    {"id": "login:b", "kind": "login", "title": "B", "age_s": 30, "do": "войди", "severity": "blocks_work"}]}


class WidgetViewTest(unittest.TestCase):
    def test_empty(self):
        v = w.build_view({"cards": []}, 100.0, 105.0)
        self.assertEqual((v["state"], v["cards"]), ("empty", []))

    def test_tabs_split_by_category_with_counts(self):
        v = w.build_view(Q, 100.0, 105.0)
        self.assertEqual([(t["key"], t["count"]) for t in v["tabs"]], [("auth", 3), ("bug", 0), ("hub", 1)])
        self.assertEqual((v["state"], v["tab"], len(v["cards"]), v["pages"], v["count"], v["blocking"]), ("cards", "auth", 3, 1, 4, True))
        self.assertEqual(v["sel"], "captcha:qwen_web")
        self.assertEqual(v["cards"][0]["tag"], "капча")
        self.assertFalse(v["cards"][0]["can_solve"])          # a captcha is solved by a person, not by an agent
        self.assertTrue(v["cards"][1]["can_solve"])
        h = w.build_view(Q, 100.0, 105.0, tab="hub")
        self.assertEqual((h["tab"], len(h["cards"])), ("hub", 1))
        self.assertTrue(h["cards"][0]["still"])

    def test_default_tab_is_the_blocking_one_and_paging(self):
        bugs = [{"id": f"bug:{i}", "kind": "bug", "title": "t", "age_s": 5, "do": "x", "severity": "attention"} for i in range(8)]
        v = w.build_view({"cards": bugs + [Q["cards"][2]]}, 100.0, 105.0)
        self.assertEqual(v["tab"], "auth")
        b = w.build_view({"cards": bugs}, 100.0, 105.0)
        self.assertEqual((b["tab"], len(b["cards"]), b["pages"], b["total"], b["blocking"]), ("bug", 6, 2, 8, False))
        second = w.build_view({"cards": bugs}, 100.0, 105.0, page=9, sel="bug:7")
        self.assertEqual((second["page"], len(second["cards"]), second["sel"]), (1, 2, "bug:7"))
        self.assertEqual(w.build_view({"cards": bugs}, 100.0, 105.0, sel="gone")["sel"], "bug:0")

    def test_alert_text_splits_into_headline_and_body(self):
        head, body, who = w.texts({"kind": "alert", "do": "Не убраны копии: 3. Они занимают место.", "why": ""})
        self.assertEqual((head, who), ("Не убраны копии: 3", "хаб"))
        head2, body2, _ = w.texts({"kind": "alert", "do": "Не убраны рабочие копии агентов: 40 (старше 12 ч). Ветки: aiye/exec-1", "why": ""})
        self.assertIn("worktree", body2)
        self.assertIn("Не опасно", body2)
        self.assertEqual(w.cat_of("something-new"), "hub")
        self.assertEqual(w.build_view(Q, 100.0, 105.0, tab="nope")["tab"], "auth")

    def test_short_blip_keeps_state_long_silence_is_lost(self):
        self.assertEqual(w.build_view(Q, 100.0, 100.0 + w.LINK_LOST_S - 1)["state"], "cards")
        v = w.build_view(Q, 100.0, 100.0 + w.LINK_LOST_S + 1)
        self.assertEqual(v["state"], "lost")
        self.assertEqual(w.build_view(None, None, 5.0)["state"], "lost")   # never reached the hub

    def test_button_words_follow_what_the_button_does(self):
        bug = {"kind": "bug", "open": {"type": "url"}}
        login = {"kind": "login", "open": {"type": "window"}}
        alert = {"kind": "alert", "open": {"type": "panel"}}
        self.assertEqual([s["label"] for s in w.slots(bug)], ["Прочитать", "Отдать агенту", "Скрыть 1 ч", "Игнорировать"])
        self.assertEqual([s["label"] for s in w.slots(login)], ["Открыть окно", "Отдать агенту", "Скрыть 1 ч", "Я сделал"])
        self.assertEqual([s["label"] for s in w.slots(alert)], ["Панель хаба", "Отдать агенту", "Скрыть 1 ч", "Скрыть сутки"])
        for c in (bug, login, alert):
            self.assertTrue(all(s["hint"] for s in w.slots(c)))
            self.assertTrue(all(len(s["label"]) <= 13 for s in w.slots(c)))

    def test_age_text(self):
        self.assertEqual([w.age_text(s) for s in (10, 240, 4000, 90000, 400000)], ["сейчас", "4 мин", "67 мин", "25 ч", "5 дн"])


if __name__ == "__main__":
    unittest.main()

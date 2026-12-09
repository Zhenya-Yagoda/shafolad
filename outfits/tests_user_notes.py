"""Тести формування користувацьких і технічних пояснень рекомендованих образів.

Перевіряється відповідність пояснень застосованим правилам,
відсутність технічних позначень у користувацьких примітках
та врахування назв подій при підборі для кількох подій.
"""
import re
import unittest

from outfits.engine import context_rules as cr
from outfits.engine import multi_context as mc
from outfits.tests_rules_stage2 import build, candidate, rules

# Технічні позначення, яких не має бути в примітках для користувача.
TECH = re.compile(r"рів(ень|ня)\s*\d|f\*|T_high|T_low|клас [A-Z]|утеплення \d")


class UserNotesTests(unittest.TestCase):
    """Примітки «Чому цей образ?» для користувача порівняно з технічними."""

    def assert_user_friendly(self, notes):
        for n in notes:
            self.assertIsNone(TECH.search(n), n)

    def test_lift_explained_without_levels(self):
        cand = candidate(("tshirt", "top"), ("blazer", "mid"), ("trousers", "bottom"), ("shoes", "shoes"))
        con = build(cand, f=2, venue="indoor")
        self.assertTrue(any("піднято до рівня 2" in x for x in con.explain(cand)))       # технічне 
        user = con.user_notes(cand)
        self.assertEqual(len(user), 1)
        self.assertIn("Піджак", user[0])
        self.assertIn("Футболка", user[0])
        self.assert_user_friendly(user)

    def test_lowering_by_mid_layer_hidden_for_user(self):
        cand = candidate(("shirt", "top"), ("cardigan", "mid"), ("trousers", "bottom"), ("shoes", "shoes"))
        con = build(cand, f=1, venue="indoor")
        self.assertTrue(any("знижує формальність" in x for x in con.explain(cand)))       # технічне 
        self.assertEqual(con.user_notes(cand), [])

    def test_weather_notes_user_friendly(self):
        cases = [
            (candidate(("tshirt", "top"), ("jeans", "bottom"), ("ankle_boots", "shoes"), ("jacket", "outer")),
             dict(t_low=1, t_high=5)),
            (candidate(("sweater", "top"), ("jeans", "bottom"), ("ankle_boots", "shoes"), ("coat", "outer")),
             dict(t_low=-12, t_high=-6)),
            (candidate(("sweater", "top"), ("jeans", "bottom"), ("sneakers", "shoes")), dict(t_low=22, t_high=31)),
        ]
        seen = 0
        for cand, kw in cases:
            try:
                con = build(cand, **kw)
            except KeyError:
                continue
            tech, user = con.explain(cand), con.user_notes(cand)
            self.assertEqual(len(tech) - sum("знижує формальність" in t for t in tech), len(user), (tech, user))
            self.assert_user_friendly(user)
            seen += len(user)
            for n in user:
                self.assertTrue(any(w in n for w in ("тепл", "мороз", "спек")), n)
        self.assertGreaterEqual(seen, 2)

    def test_constraints_without_user_notes_fall_back(self):
        cand = candidate(("tshirt", "top"), ("jeans", "bottom"), ("sneakers", "shoes"))
        con = build(cand, f=1, venue="indoor")
        legacy = cr.Constraints(con.context, None, frozenset(), None, lambda c: ["технічно"], lambda c: [])
        self.assertEqual(legacy.user_notes(cand), ["технічно"])

    def test_multi_event_labels_and_user_text(self):
        cand = candidate(("tshirt", "top"), ("blazer", "mid"), ("trousers", "bottom"), ("shoes", "shoes"))
        a = build(cand, f=2, venue="indoor")
        b = build(cand, f=1, venue="indoor")
        combined = mc.combine([mc.Part(a.context, a, "Робота"), mc.Part(b.context, b, "Кава")], rules().cfg)
        user = combined.user_notes(cand)
        self.assertTrue(user and all(n.startswith(("Робота: ", "Кава: ")) for n in user), user)
        self.assert_user_friendly(user)


if __name__ == "__main__":
    unittest.main()

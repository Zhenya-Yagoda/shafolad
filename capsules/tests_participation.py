"""Блок «Що взяти»: участь речей рахується за показаними образами й комплектами, а не за всіма допустимими
поєднаннями (engine participation лишається окремим показником універсальності й знімком у params)."""
import io
import re
from types import SimpleNamespace as NS

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase

from .services_v3 import saved_universal_view, shown_participation

User = get_user_model()


def it(pk):
    return NS(pk=pk)


def kit(*parts):
    return NS(outfit=NS(items=[NS(item=item, role=role) for item, role in parts]))


def outfit(base, *variants):
    return NS(base=list(base), variants=list(variants))


class ShownParticipationTests(SimpleTestCase):
    """Участь речей за показаними комплектами: кожен комплект і кожна річ рахуються один раз."""

    def counts(self, items, outfits):
        return {item.pk: p for item, p in shown_participation(items, outfits)}

    def test_one_condition_shared_outer_counts_shown_kits(self):
        tops, bottoms = [it(1), it(2), it(3)], [it(4), it(5)]
        jacket, boots = it(9), it(8)
        outs = [outfit([t, b], kit((t, "top"), (b, "bottom"), (boots, "shoes"), (jacket, "outer")))
                for t, b in ((tops[0], bottoms[0]), (tops[0], bottoms[1]), (tops[1], bottoms[0]),
                             (tops[1], bottoms[1]), (tops[2], bottoms[0]))]
        c = self.counts(tops + bottoms + [jacket, boots], outs)
        kits_total = sum(len(o.variants) for o in outs)
        self.assertEqual(kits_total, 5)
        self.assertEqual(c[9], {"bases": 0, "outfits": 5})            # не «у 10 комплектах»
        self.assertEqual(c[8], {"bases": 0, "outfits": 5})
        self.assertEqual(c[1], {"bases": 2, "outfits": 2})
        self.assertEqual(c[4], {"bases": 3, "outfits": 3})
        for p in c.values():
            self.assertLessEqual(p["outfits"], kits_total)
            self.assertLessEqual(p["bases"], len(outs))

    def test_several_conditions_kit_counted_once_and_layer_not_duplicated(self):
        shirt, sweater, jeans, trousers, boots, coat = it(1), it(2), it(3), it(4), it(5), it(6)
        outs = [
            # образ 1: два комплекти (тепло / холодно); светр - шар у холодному комплекті
            outfit([shirt, jeans],
                   kit((shirt, "top"), (jeans, "bottom"), (boots, "shoes")),
                   kit((shirt, "top"), (sweater, "mid"), (jeans, "bottom"), (boots, "shoes"), (coat, "outer"))),
            # образ 2: светр - основа; один комплект, придатний для обох умов (показується один раз)
            outfit([sweater, trousers], kit((sweater, "top"), (trousers, "bottom"), (boots, "shoes"), (coat, "outer"))),
        ]
        c = self.counts([shirt, sweater, jeans, trousers, boots, coat], outs)
        self.assertEqual(c[2], {"bases": 1, "outfits": 2})            # основа одного образу + шар в іншому
        self.assertEqual(c[1], {"bases": 1, "outfits": 2})            # один образ, два комплекти
        self.assertEqual(c[5], {"bases": 0, "outfits": 3})
        self.assertEqual(c[6], {"bases": 0, "outfits": 2})
        self.assertEqual(c[4], {"bases": 1, "outfits": 1})

    def test_item_twice_in_kit_or_base_counted_once(self):
        a = it(1)
        outs = [outfit([a, a], kit((a, "top"), (a, "mid")))]
        self.assertEqual(self.counts([a], outs)[1], {"bases": 1, "outfits": 1})


class SavedCapsuleTakeListTests(TestCase):
    """Стара збережена капсула зі знімком participation (потенціал допустимих поєднань): сторінка показує числа
    з показаних комплектів, знімок і база не змінюються."""

    def setUp(self):
        from outfit_genai.tests_capsule_viz import make_capsule
        from .tests_ratings import make_items
        call_command("load_reference_data", stdout=io.StringIO())
        self.user = User.objects.create_user(email="take@example.net", password="S3cure-pass-123")
        p = self.user.profile
        t1, t2, b1, s1, o1 = make_items(p, 5)
        self.items = (t1, t2, b1, s1, o1)
        self.cap = make_capsule(p, [
            [[(t1, "top"), (b1, "bottom"), (s1, "shoes"), (o1, "outer")]],
            [[(t2, "top"), (b1, "bottom"), (s1, "shoes")], [(t2, "top"), (b1, "bottom"), (s1, "shoes"), (o1, "outer")]],
        ])
        params = self.cap.params
        params["result"]["participation"] = {str(i.pk): {"bases": 7, "outfits": 88} for i in self.items}
        self.cap.params = params
        self.cap.save()
        self.client.force_login(self.user)

    def test_counts_from_shown_kits(self):
        t1, t2, b1, s1, o1 = self.items
        view = saved_universal_view(self.cap)
        c = {item.pk: p for item, p in view.items}
        self.assertEqual(c[s1.pk], {"bases": 0, "outfits": 3})
        self.assertEqual(c[o1.pk], {"bases": 0, "outfits": 2})
        self.assertEqual(c[b1.pk], {"bases": 2, "outfits": 3})
        self.assertEqual(c[t2.pk], {"bases": 1, "outfits": 2})
        html = self.client.get(self.cap.get_absolute_url()).content.decode()
        notes = re.findall(r'<span class="sl-outfit-note">(.*?)</span>', html)
        self.assertIn("у 3 комплектах", notes)                      # взуття
        self.assertIn("у 2 образах · у 3 комплектах", notes)        # низ
        self.assertNotIn("у 0 образах", html)
        self.assertNotIn("88", "".join(notes))
        self.cap.refresh_from_db()
        self.assertEqual(self.cap.params["result"]["participation"][str(s1.pk)], {"bases": 7, "outfits": 88})

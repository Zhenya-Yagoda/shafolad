"""Перевірка конфігурації експериментів формування капсул (scenarios_final.json).

Перевіряється відповідність сценаріїв і блоків точного перебору доступним варіантам застосунку,
збереження параметрів незмінених сценаріїв із scenarios_v3.json
та відмінність замінених сценаріїв лише за відповідним варіантом.

Працездатність конфігурації перевіряється коротким запуском експерименту в режимі READ ONLY.
"""
import copy
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from django.conf import settings
from django.db import connection
from django.test import TestCase, TransactionTestCase, override_settings

from .tests_experiments_v3 import MODEL_READY, _setup_wardrobe

EXP = Path(settings.BASE_DIR) / "capsules" / "experiments"
UNCHANGED = ("S1", "S1L", "S3W", "S5", "S6", "S7", "S8")
REPLACED = {"S2C": ("S2", "travel_variant", "sea", "city"),
            "S4W": ("S4", "character", "mixed", "work"),
            "S4WL": ("S4L", "character", "mixed", "work")}
TMP = tempfile.mkdtemp(prefix="capsule-exp-final-")


def load(name):
    return json.loads((EXP / name).read_text(encoding="utf-8"))


class FinalConfigTests(TestCase):
    """Склад остаточної конфігурації та її відповідність scenarios_v3.json і формі застосунку."""

    def setUp(self):
        self.final = load("scenarios_final.json")
        self.v3 = load("scenarios_v3.json")
        self.by = {s["id"]: s for s in self.final["scenarios"]}
        self.v3_by = {s["id"]: s for s in self.v3["scenarios"]}

    def forms(self):
        for sc in self.final["scenarios"]:
            yield sc["id"], sc["form"]
        for key in ("exact", "exact_hard", "exact_limited"):
            yield key, self.final[key]["form"]

    def test_scenario_set_and_new_ids(self):
        self.assertEqual(list(self.by), ["S1", "S1L", "S2C", "S3W", "S4W", "S4WL", "S5", "S6", "S7", "S8"])
        for new_id in REPLACED:
            self.assertNotIn(new_id, self.v3_by)              # нові ідентифікатори не збігаються зі старими
        self.assertEqual(self.final["config_id"], "final_ui_2026-12-03")

    def test_only_values_available_in_final_ui(self):
        from .forms_v3 import (ACCESSORY_LABELS, HIDDEN_DRESSY_EVENTS, HIDDEN_VARIANTS, MAX_MANUAL_CONDITIONS,
                               CapsuleV3Form)
        form = CapsuleV3Form()
        travel = {r.data["value"] for r in form.travel_radios}
        characters = {r.data["value"] for r in form.character_radios}
        events = {code for code, _ in form.fields["dressy_event"].widget.choices}
        self.assertEqual(travel, {"city", "business"})
        self.assertEqual(characters, {"casual", "work"})
        self.assertEqual(events, {"dining", "party"})
        for name, f in self.forms():
            with self.subTest(name):
                if f["kind"] == "travel":
                    self.assertIn(f["travel_variant"], travel)
                else:
                    self.assertIn(f["character"], characters)
                self.assertNotIn(f.get("travel_variant") or f.get("character"), HIDDEN_VARIANTS)
                if f.get("dressy"):
                    self.assertIn(f["dressy_event"], events)
                    self.assertNotIn(f["dressy_event"], HIDDEN_DRESSY_EVENTS)
                    self.assertFalse(f["kind"] == "travel" and f["travel_variant"] == "business")
                self.assertIn(f["weather_mode"], ("manual", "season"))
                if f["kind"] == "seasonal":
                    self.assertNotEqual(f["weather_mode"], "forecast")
                self.assertLessEqual(len(f.get("manual_conditions", [])), MAX_MANUAL_CONDITIONS)
                self.assertTrue(set(f.get("accessories", [])) <= set(ACCESSORY_LABELS))
                if "max_items" in f:
                    field = form.fields["max_items"]
                    self.assertTrue(field.min_value <= f["max_items"] <= field.max_value)
        for sc in self.final["scenarios"]:
            self.assertNotIn("extra_occasions", sc)           # ситуації задає лише форма

    def test_all_scenarios_and_blocks_pass_the_form(self):
        from .experiments_v3 import load_scenarios, scenario_form
        self.assertEqual(len(load_scenarios(EXP / "scenarios_final.json")), 10)
        for name, f in self.forms():
            with self.subTest(name):
                scenario_form({"id": name, "form": f})        # ExperimentError, якщо форма не приймає

    def test_unchanged_parts_identical_to_v3(self):
        for sid in UNCHANGED:
            self.assertEqual(self.by[sid], self.v3_by[sid], sid)
        self.assertEqual(self.final["exact"], self.v3["exact"])
        self.assertEqual(self.final["exact_limited"], self.v3["exact_limited"])
        expected_hard = copy.deepcopy(self.v3["exact_hard"])
        expected_hard["form"]["character"] = "work"
        self.assertEqual(self.final["exact_hard"], expected_hard)
        self.assertEqual((self.final["exact"]["runs"], self.final["exact_hard"]["runs"],
                          self.final["exact_limited"]["runs"]), (20, 10, 10))

    def test_replacements_change_only_the_hidden_variant(self):
        for new_id, (old_id, field, old_value, new_value) in REPLACED.items():
            with self.subTest(new_id):
                new, old = self.by[new_id], self.v3_by[old_id]
                self.assertEqual(new["replaces"], old_id)
                self.assertEqual(old["form"][field], old_value)
                self.assertEqual(new["form"][field], new_value)
                self.assertEqual({k: v for k, v in new["form"].items() if k != field},
                                 {k: v for k, v in old["form"].items() if k != field})
                self.assertEqual(new.get("previous_objective"), old.get("previous_objective"))

    def test_s2c_is_the_same_task_as_s2(self):
        from .experiments_v3 import scenario_form
        from .forms_v3 import occasions_of
        new, old = scenario_form(self.by["S2C"]), scenario_form(self.v3_by["S2"])
        self.assertEqual(occasions_of(new), occasions_of(old))   # «місто» й «море» - та сама ситуація «прогулянка»
        for key in ("outfits", "manual_conditions", "season", "accessories", "dressy", "max_items"):
            self.assertEqual(new.get(key), old.get(key), key)
        self.assertEqual(occasions_of(scenario_form(self.by["S4W"])), [("work", None)])

    def test_v3_file_left_for_reproducing_previous_run(self):
        self.assertEqual(self.v3_by["S2"]["form"]["travel_variant"], "sea")
        self.assertEqual(self.v3["exact_hard"]["form"]["character"], "mixed")


@unittest.skipUnless(MODEL_READY and connection.vendor == "postgresql", "потрібні torch, модель C і PostgreSQL")
@override_settings(MEDIA_ROOT=TMP)
class FinalConfigReadOnlyRunTests(TransactionTestCase):
    """Короткий прогін остаточної конфігурації на тестовому гардеробі: режим READ ONLY і всі файли результатів."""
    serialized_rollback = True

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(TMP, ignore_errors=True)

    def test_final_config_runs_read_only(self):
        from . import experiments_v3 as ex
        user = _setup_wardrobe(self, "capsule-exp-final@shafolad.local")
        final = load("scenarios_final.json")
        by = {s["id"]: s for s in final["scenarios"]}
        out = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, out, True)
        before = ex.db_snapshot(user.profile)
        hard = dict(final["exact_hard"], runs=2)
        summary = ex.run(user.profile, [by["S2C"], by["S4WL"]], out, repeats=1,
                         exact_cfg={"hard": hard}, log=lambda *_: None)
        self.assertTrue(summary["database_unchanged"])
        self.assertTrue(summary["read_only_transaction"])
        self.assertEqual(before, ex.db_snapshot(user.profile))
        for name in ("runs.csv", "exact.csv", "summary.json", "scenarios.json"):
            self.assertTrue((out / name).exists(), name)
        saved = json.loads((out / "scenarios.json").read_text(encoding="utf-8"))
        self.assertEqual([s["id"] for s in saved["scenarios"]], ["S2C", "S4WL"])
        self.assertEqual(saved["exact"]["hard"]["form"]["character"], "work")   # конфігурацію записано у результати
        self.assertEqual(summary["A_correctness"]["rule_violations"], 0)
        self.assertEqual(summary["C_heuristic"]["hard"]["errors_v3_below_optimum"], 0)

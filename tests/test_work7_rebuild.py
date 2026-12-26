"""build -> apply -> rebuild regressions for work7 (issue #175).

``work7 build`` regenerates the registry from ``named_entities.jsonl`` but the
registry also holds human-reviewed knowledge (confirmed / rejected AKA).  A
rebuild must reconcile the two instead of overwriting curation.  The suite is
hermetic: a temp directory stands in for the environment (``resolve_environment``
and ``REPO_ROOT`` are patched), no Ollama / spaCy / network, and the CLI entry
points (``build`` / ``apply``) are driven through ``work7.main``.
"""

import contextlib
import io
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import work7  # noqa: E402

ENTITIES = [
    {"display": "Adam Wittek", "variants": ["Adam Wittek", "ADAM WITTEK"], "count": 5},
    {"display": "Adam Witteks", "variants": ["Adam Witteks"], "count": 2},
    {"display": "Kyma", "variants": ["Kyma"], "count": 3},
]


class RebuildTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="work7-rebuild-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), ignore_errors=True)
        self.registry = self.tmp / "canonical_tags.json"
        self.backup = self.tmp / "aliases.curated.json"
        self.entities = self.tmp / "named_entities.jsonl"
        self.write_entities(ENTITIES)

    # -- helpers ------------------------------------------------------------

    def write_entities(self, records):
        self.entities.write_text(
            "\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n",
            encoding="utf-8",
        )

    def run_cli(self, *argv):
        env = mock.patch.object(
            work7.config_loader, "resolve_environment", return_value=("T", {"env_dir": self.tmp})
        )
        root = mock.patch.object(work7, "REPO_ROOT", self.tmp)
        args = mock.patch.object(sys, "argv", ["work7", *argv])
        quiet = (
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        )
        with env, root, args, quiet[0], quiet[1]:
            return work7.main()

    def build(self, *extra):
        return self.run_cli(
            "build",
            "--input",
            str(self.entities),
            "--candidates",
            "",
            "--out",
            str(self.registry),
            *extra,
        )

    def apply(self, decisions):
        path = self.tmp / "decisions.json"
        path.write_text(json.dumps(decisions), encoding="utf-8")
        return self.run_cli("apply", "--registry", str(self.registry), "--decisions", str(path))

    def load(self):
        return json.loads(self.registry.read_text(encoding="utf-8"))

    def ent(self, entity_id, registry=None):
        found = [e for e in (registry or self.load()) if e["id"] == entity_id]
        self.assertEqual(len(found), 1, f"{entity_id} should appear exactly once")
        return found[0]

    def confirm(self, entity_id, alias):
        self.apply([{"entity_id": entity_id, "alias": alias, "decision": "confirm"}])

    def reject(self, entity_id, alias):
        self.apply([{"entity_id": entity_id, "alias": alias, "decision": "drop"}])

    def assert_build_aborts_unchanged(self, expected_text=None):
        before = self.registry.read_bytes()
        backup_before = self.backup.read_bytes()
        with self.assertRaises(SystemExit) as ctx:
            self.build("--backup")
        if expected_text:
            self.assertIn(expected_text, str(ctx.exception))
        self.assertEqual(self.registry.read_bytes(), before)
        self.assertEqual(self.backup.read_bytes(), backup_before)


class TestCuratedKnowledgeSurvivesRebuild(RebuildTestCase):
    def test_first_build_with_missing_destination_is_normal(self):
        self.assertFalse(self.registry.exists())
        self.assertEqual(self.build(), 0)
        self.assertEqual({e["id"] for e in self.load()}, {"adam-wittek", "adam-witteks", "kyma"})

    def test_confirmed_alias_survives_with_exact_metadata_and_resolves(self):
        self.build()
        self.confirm("adam-wittek", "Bravo")
        before = self.ent("adam-wittek")
        confirmed = [a for a in before["aliases"] if a["form"] == "Bravo"]
        self.assertEqual(len(confirmed), 1)
        self.assertEqual(confirmed[0]["by"], "human")

        self.build()
        after = self.ent("adam-wittek")
        self.assertEqual(after["id"], before["id"])
        self.assertEqual([a for a in after["aliases"] if a["form"] == "Bravo"], confirmed)
        single, multi = work7.build_alias_index(self.load())
        self.assertEqual(single.get("bravo"), "adam-wittek")
        ids, _unresolved = work7.resolve_image("Bravo shipped it", single, multi)
        self.assertIn("adam-wittek", ids)

    def test_confirmed_proposal_keeps_its_promoted_metadata(self):
        self.build()
        self.confirm("adam-wittek", "Adam Witteks")
        promoted = [a for a in self.ent("adam-wittek")["aliases"] if a["kind"] == "aka"]
        self.assertEqual(len(promoted), 1)
        self.build()
        entity = self.ent("adam-wittek")
        self.assertEqual([a for a in entity["aliases"] if a["kind"] == "aka"], promoted)
        # the confirmed form is not requeued as a proposal either
        self.assertEqual(entity["proposed_aka"], [])

    def test_rejected_proposal_stays_a_tombstone_and_unconfirmed(self):
        self.build()
        self.assertEqual(
            [p["form"] for p in self.ent("adam-wittek")["proposed_aka"]], ["Adam Witteks"]
        )
        self.reject("adam-wittek", "Adam Witteks")
        tombstone = self.ent("adam-wittek")["proposed_aka"][0]
        self.assertEqual(tombstone["status"], "deprecated")

        self.build()
        entity = self.ent("adam-wittek")
        self.assertEqual(entity["proposed_aka"], [tombstone])
        self.assertEqual([a for a in entity["aliases"] if a["kind"] == "aka"], [])
        single, multi = work7.build_alias_index(self.load())
        self.assertNotEqual(single.get("adam witteks"), "adam-wittek")
        self.assertFalse(any(f == "adam witteks" and i == "adam-wittek" for f, i, _ in multi))

    def test_undecided_proposals_are_regenerated_not_duplicated(self):
        self.build()
        first = self.ent("adam-wittek")["proposed_aka"]
        self.build()
        self.build()
        self.assertEqual(self.ent("adam-wittek")["proposed_aka"], first)

    def test_unchanged_input_rebuild_is_idempotent(self):
        self.build()
        self.confirm("adam-wittek", "Bravo")
        self.reject("adam-wittek", "Adam Witteks")
        self.build()
        settled = self.registry.read_bytes()
        self.build()
        self.assertEqual(self.registry.read_bytes(), settled)
        entity = self.ent("adam-wittek")
        self.assertEqual(len([a for a in entity["aliases"] if a["form"] == "Bravo"]), 1)
        self.assertEqual(len(entity["proposed_aka"]), 1)

    def test_counts_are_refreshed_not_summed(self):
        self.build()
        self.confirm("adam-wittek", "Bravo")
        self.write_entities([dict(ENTITIES[0], count=9), ENTITIES[1], dict(ENTITIES[2], count=1)])
        self.build()
        self.assertEqual(self.ent("adam-wittek")["count"], 9)
        self.assertEqual(self.ent("kyma")["count"], 1)
        self.build()
        self.assertEqual(self.ent("adam-wittek")["count"], 9)

    def test_non_human_aka_is_never_upgraded_to_confirmed(self):
        self.build()
        registry = self.load()
        loose = {"form": "Loose", "kind": "aka", "relation": "aka", "count": 4}
        self.ent("kyma", registry)["aliases"].append(dict(loose))
        self.registry.write_text(json.dumps(registry), encoding="utf-8")
        self.build()
        aliases = self.ent("kyma")["aliases"]
        self.assertIn(loose, aliases)
        single, _multi = work7.build_alias_index(self.load())
        self.assertNotIn("loose", single)

    def test_curated_alias_takes_precedence_over_generated_orthographic(self):
        self.write_entities(
            [{"display": "Adam Wittek", "variants": ["Adam Wittek", "Wittek Adam"], "count": 4}]
        )
        self.build()
        registry = self.load()
        ortho = [a["form"] for a in registry[0]["aliases"] if a["kind"] == "orthographic"]
        self.assertEqual(ortho, ["Wittek Adam"])
        curated = {"form": "Wittek Adam", "kind": "aka", "relation": "member", "by": "human"}
        registry[0]["aliases"] = [curated]
        self.registry.write_text(json.dumps(registry), encoding="utf-8")
        self.build()
        self.assertEqual(self.ent("adam-wittek")["aliases"], [curated])

    def test_status_and_canonical_display_are_retained(self):
        self.build()
        registry = self.load()
        wittek = self.ent("adam-wittek", registry)
        wittek["status"] = "deprecated"
        wittek["canonical"] = "Adam  Wittek (curated)"
        self.registry.write_text(json.dumps(registry), encoding="utf-8")
        self.build()
        wittek = self.ent("adam-wittek")
        self.assertEqual(wittek["status"], "deprecated")
        self.assertEqual(wittek["canonical"], "Adam  Wittek (curated)")


class TestAbsentEntities(RebuildTestCase):
    def test_absent_entity_with_confirmed_alias_is_retained_with_zero_count(self):
        self.build()
        self.confirm("kyma", "K-Product")
        before = self.ent("kyma")
        self.write_entities(ENTITIES[:2])
        self.build()
        after = self.ent("kyma")
        self.assertEqual(after["count"], 0)
        self.assertEqual(after["id"], before["id"])
        self.assertEqual(after["status"], before["status"])
        self.assertEqual(after["canonical"], before["canonical"])
        self.assertEqual(
            [a for a in after["aliases"] if a["kind"] == "aka"],
            [a for a in before["aliases"] if a["kind"] == "aka"],
        )
        # and it survives further rebuilds untouched
        settled = self.registry.read_bytes()
        self.build()
        self.assertEqual(self.registry.read_bytes(), settled)

    def test_absent_entity_with_only_a_rejected_proposal_is_retained(self):
        self.build()
        self.reject("adam-wittek", "Adam Witteks")
        self.write_entities([ENTITIES[2]])  # Wittek entities vanish from the input
        self.build()
        wittek = self.ent("adam-wittek")
        self.assertEqual(wittek["count"], 0)
        self.assertEqual([p["status"] for p in wittek["proposed_aka"]], ["deprecated"])
        # a rejected-only entity is not pruned by finalize on a further build either
        self.build()
        self.assertEqual(self.ent("adam-wittek")["count"], 0)

    def test_uncurated_absent_entity_is_still_pruned(self):
        self.build()
        self.write_entities(ENTITIES[:2])
        self.build()
        self.assertEqual({e["id"] for e in self.load()}, {"adam-wittek", "adam-witteks"})

    def test_absent_entity_returning_adopts_current_count(self):
        self.build()
        self.confirm("kyma", "K-Product")
        self.write_entities(ENTITIES[:2])
        self.build()
        self.write_entities(ENTITIES)
        self.build()
        self.assertEqual(self.ent("kyma")["count"], 3)
        self.assertEqual(
            [a["form"] for a in self.ent("kyma")["aliases"] if a["kind"] == "aka"],
            ["K-Product"],
        )

    def test_finalize_keeps_tombstone_only_entity_but_prunes_uncurated(self):
        tomb = {
            "id": "t",
            "type": "Other",
            "canonical": "T",
            "aliases": [],
            "count": 0,
            "status": "active",
            "proposed_aka": [{"form": "x", "status": "deprecated"}],
        }
        bare = dict(tomb, id="b", canonical="B", proposed_aka=[{"form": "x"}])
        out = work7.finalize([tomb, bare], backup=False, repo_root=self.tmp)
        self.assertEqual([e["id"] for e in out], ["t"])


class TestIdentityMatching(RebuildTestCase):
    def test_unique_orthographic_match_keeps_old_identity(self):
        self.write_entities([{"display": "Adam Wittek", "count": 5}])
        self.build()
        self.confirm("adam-wittek", "Bravo")
        # the new input only knows the Hungarian word order; a different slug/id
        self.write_entities([{"display": "Wittek Adam", "count": 7}])
        self.build()
        registry = self.load()
        self.assertEqual([e["id"] for e in registry], ["adam-wittek"])
        wittek = registry[0]
        self.assertEqual(wittek["canonical"], "Adam Wittek")
        self.assertEqual(wittek["count"], 7)
        self.assertIn(
            {"form": "Wittek Adam", "kind": "orthographic", "relation": "identity"},
            wittek["aliases"],
        )
        self.assertEqual([a["form"] for a in wittek["aliases"] if a["kind"] == "aka"], ["Bravo"])

    def test_exact_id_wins_over_name_key(self):
        generated = [self._gen("adam-wittek", "Adam Wittek", 3)]
        existing = [self._old("adam-wittek", "Adam Wittek renamed")]
        canon, stats = work7.reconcile_registry(generated, existing)
        self.assertEqual(stats["matched"], 1)
        self.assertEqual(canon[0]["canonical"], "Adam Wittek renamed")

    def test_ambiguous_generated_matches_abort(self):
        generated = [
            self._gen("adam-wittek", "Adam Wittek", 3),
            self._gen("adam-wittek", "Adam  Wittek", 1),
        ]
        with self.assertRaises(work7.RegistryReconcileError):
            work7.reconcile_registry(generated, [self._old("adam-wittek", "Adam Wittek")])
        # name-key ambiguity (no exact id)
        generated = [
            self._gen("a-1", "Adam Wittek", 3),
            self._gen("a-2", "Wittek Adam", 1),
        ]
        with self.assertRaises(work7.RegistryReconcileError):
            work7.reconcile_registry(generated, [self._old("other", "Adam Wittek")])

    def test_two_old_entities_claiming_one_generated_abort(self):
        generated = [self._gen("adam-wittek", "Adam Wittek", 3)]
        existing = [self._old("one", "Wittek Adam"), self._old("two", "Adam Wittek")]
        with self.assertRaises(work7.RegistryReconcileError):
            work7.reconcile_registry(generated, existing)

    def _gen(self, id_, canonical, count):
        return {
            "id": id_,
            "type": "Person",
            "confidence": 1.0,
            "canonical": canonical,
            "aliases": [],
            "count": count,
            "status": "active",
            "proposed_aka": [],
        }

    def _old(self, id_, canonical):
        return dict(self._gen(id_, canonical, 9), aliases=[{"form": "Bravo", "kind": "aka"}])


class TestBadExistingRegistryAbortsBeforeAnyWrite(RebuildTestCase):
    def setUp(self):
        super().setUp()
        self.build()
        self.confirm("adam-wittek", "Bravo")
        self.backup.write_bytes(b'[{"canonical": "sentinel"}]\n')

    def overwrite_registry(self, text):
        self.registry.write_text(text, encoding="utf-8")

    def test_unparseable_json(self):
        self.overwrite_registry("{not json")
        self.assert_build_aborts_unchanged("unreadable")

    def test_empty_file(self):
        self.overwrite_registry("")
        self.assert_build_aborts_unchanged()

    def test_not_a_list(self):
        self.overwrite_registry('{"entities": []}')
        self.assert_build_aborts_unchanged("not a list")

    def test_entry_is_not_an_object(self):
        self.overwrite_registry('["adam-wittek"]')
        self.assert_build_aborts_unchanged("not an entity object")

    def test_entry_without_id(self):
        self.overwrite_registry('[{"canonical": "Adam Wittek"}]')
        self.assert_build_aborts_unchanged("'id'")

    def test_malformed_alias_list(self):
        self.overwrite_registry('[{"id": "x", "canonical": "X", "aliases": "oops"}]')
        self.assert_build_aborts_unchanged("aliases")

    def test_duplicate_ids(self):
        registry = self.load()
        registry.append(dict(registry[0], canonical="Another Name"))
        self.overwrite_registry(json.dumps(registry))
        self.assert_build_aborts_unchanged("duplicate id")

    def test_ambiguous_name_match(self):
        registry = [
            {"id": "one", "canonical": "Wittek Adam", "aliases": [], "proposed_aka": []},
            {"id": "two", "canonical": "Adam Wittek", "aliases": [], "proposed_aka": []},
        ]
        self.overwrite_registry(json.dumps(registry))
        self.assert_build_aborts_unchanged("ambiguous")

    def test_registry_path_that_is_a_directory(self):
        self.registry.unlink()
        self.registry.mkdir()
        before = self.backup.read_bytes()
        with self.assertRaises(SystemExit):
            self.build("--backup")
        self.assertEqual(self.backup.read_bytes(), before)


class TestBackupUsesReconciledRegistry(RebuildTestCase):
    def test_rebuild_with_backup_keeps_the_confirmed_aka_subset(self):
        self.build("--backup")
        self.confirm("adam-wittek", "Bravo")
        self.build("--backup")
        backed_up = json.loads(self.backup.read_text(encoding="utf-8"))
        self.assertEqual([b["canonical"] for b in backed_up], ["Adam Wittek"])
        self.assertEqual([a["form"] for a in backed_up[0]["aliases"]], ["Bravo"])
        self.assertEqual(backed_up[0]["aliases"][0]["by"], "human")

        # still there after another rebuild, and for an absent curated entity
        self.write_entities([ENTITIES[2]])
        self.build("--backup")
        backed_up = json.loads(self.backup.read_text(encoding="utf-8"))
        self.assertEqual([b["canonical"] for b in backed_up], ["Adam Wittek"])


if __name__ == "__main__":
    unittest.main()

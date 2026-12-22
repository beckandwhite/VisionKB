"""Behavioural coverage for work7 -- the canonical-tag registry (issue #135).

``work7`` is the consolidation + tagging layer: it ortho-merges surface
spellings into one canonical entity, proposes AKA links, and resolves
screenshot text to canonical tags. Every function under test here is pure
stdlib logic (no Ollama, no Pillow, no spacy), so the suite is fully hermetic:
each test works on plain in-memory fixtures or, where a real file is needed
(``load_entities``, ``add_scene_entities``, ``finalize``'s backup), a
per-test temporary directory.

Covered:
    * ``norm_key``          -- 2-token order ambiguity, 3+ token order, dedup,
                               stopword/empty token drop.
    * ``slug``              -- diacritics fold BEFORE punctuation stripping,
                               spaces -> dashes, [a-z0-9-] cap at 80 chars.
    * ``recommend_type``    -- Group suffix/prefix, Place wordlist, Product
                               wordlist + UI adjacency, Scene hyphenation, the
                               Person fallback (1 vs 2 token confidence), Other.
    * ``ortho_merge``       -- case/diacritic variants collapse, counts sum,
                               distinct entities stay separate.
    * ``propose_structural``/``propose_fuzzy``/``_variant_sim`` -- quoted-dash
                               and arrow shapes, threshold boundary, dedup.
    * ``build_alias_index``/``resolve_image`` -- every variant folds to the
                               canonical, unknown mentions land unresolved.
    * ``promote_alias``/``demote_alias`` -- promotion is append-only and
                               idempotent; demotion targets one form only.
    * ``load_entities``     -- malformed lines skipped, variants defaulted.
    * ``attach_proposals``/``finalize`` -- proposals land in the review queue,
                               not aliases; finalize filters empties.
"""

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import work7  # noqa: E402
from text_fold import fold  # noqa: E402


class Work7TestCase(unittest.TestCase):
    """Shared scaffolding: a per-test temp tree (unittest analogue of pytest's
    tmp_path fixture -- same pattern as tests/test_work5.py)."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="work7-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), ignore_errors=True)

    def _write_lines(self, name, records):
        """Write ``records`` as one JSON object per line; return the Path."""
        path = self.tmp / name
        path.write_text(
            "\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n",
            encoding="utf-8",
        )
        return path

    def _canon(self, canonical, count=1, type_="Other", id_=None, **extra):
        """A minimal canonical-entity dict shaped like ortho_merge's output."""
        ent = {
            "id": id_ or work7.slug(canonical),
            "type": type_,
            "confidence": 0.5,
            "canonical": canonical,
            "aliases": [],
            "count": count,
            "status": "active",
            "proposed_aka": [],
        }
        ent.update(extra)
        return ent


class TestNormKey(Work7TestCase):
    """``norm_key`` keys 2-token names on the sorted pair; 3+ keep order."""

    def test_two_token_names_fold_to_the_same_sorted_key(self):
        # Hungarian "Family Given" == Western "Given Family" for a 2-token name.
        hu = work7.norm_key(["Wittek", "Ádám"])
        west = work7.norm_key(["Ádám", "wittek"])
        self.assertEqual(hu, west)
        self.assertEqual(hu, tuple(sorted(hu)), "2-token keys are sorted")

    def test_two_token_key_is_case_insensitive(self):
        self.assertEqual(
            work7.norm_key(["Adam", "Wittek"]),
            work7.norm_key(["wittek", "adam"]),
        )

    def test_three_token_names_keep_their_order(self):
        # 3+ tokens must NOT be sorted: name order carries meaning.
        key = work7.norm_key(["John", "Ronald", "Tolkien"])
        self.assertEqual(key, ("john", "ronald", "tolkien"))
        self.assertNotEqual(
            key,
            work7.norm_key(["ronald", "john", "tolkien"]),
            "3-token order is significant, not folded",
        )

    def test_duplicate_folded_tokens_are_deduped(self):
        # "Wittek" appearing twice (or in two spellings) collapses to one token.
        self.assertEqual(work7.norm_key(["Adam", "adam", "Ádám", "wittek"]), ("adam", "wittek"))
        self.assertEqual(len(set(work7.norm_key(["Wittek", "wittek"]))), 1)

    def test_empty_tokens_drop_out(self):
        # fold("") is empty -> dropped; empty input yields the empty key.
        self.assertEqual(work7.norm_key(["", "Adam", ""]), ("adam",))
        self.assertEqual(work7.norm_key([]), ())


class TestSlug(Work7TestCase):
    """``slug`` folds diacritics BEFORE stripping punctuation."""

    def test_diacritics_fold_before_punctuation_stripping(self):
        # A diacritic-DROPPING order would corrupt this to something like
        # "dm-wittek"; folding first keeps the "á" -> "a" and the whole name.
        self.assertEqual(work7.slug("Ádám Wittek"), "adam-wittek")

    def test_spaces_become_dashes(self):
        self.assertEqual(work7.slug("United Kingdom"), "united-kingdom")

    def test_result_is_capped_and_restricted_to_a_z09(self):
        long = "x" * 200
        slugged = work7.slug(long)
        self.assertEqual(len(slugged), 80, "slug is capped at 80 chars")
        self.assertRegex(slugged, r"^[a-z0-9\-]*$", "only [a-z0-9-] survive")
        # Punctuation is stripped (letters kept, not replaced by dashes).
        self.assertEqual(work7.slug("a/b.c:d"), "abcd")


class TestRecommendType(Work7TestCase):
    """``recommend_type`` scores concrete evidence over the Person fallback."""

    def test_group_suffix_wordlist_hit(self):
        type_, conf = work7.recommend_type("Bravo Squad", 3)
        self.assertEqual(type_, "Group")
        self.assertGreater(conf, 0.0)

    def test_group_prefix_wordlist_hit(self):
        type_, _ = work7.recommend_type("Team Alpha", 1)
        self.assertEqual(type_, "Group")

    def test_place_wordlist_hit_dominates_person_fallback(self):
        # A 2-token capitalised name would otherwise be Person 0.8; the Place
        # wordlist hit is concrete and must win.
        type_, conf = work7.recommend_type("Adam Hungary", 1)
        self.assertEqual(type_, "Place")
        self.assertGreaterEqual(conf, 0.5)

    def test_product_wordlist_hit(self):
        type_, _ = work7.recommend_type("kubernetes cluster", 1)
        self.assertEqual(type_, "Product")

    def test_ui_word_grants_product_score_without_concrete_evidence(self):
        # UI adjacency alone is 0.4 (non-concrete) but still beats nothing.
        type_, _ = work7.recommend_type("terminal window", 1)
        self.assertEqual(type_, "Product")

    def test_hyphenated_multiword_is_scene(self):
        # 2+ tokens with a hyphen in the display -> Scene.
        type_, _ = work7.recommend_type("night-time sky", 2)
        self.assertEqual(type_, "Scene")

    def test_bare_capitalised_name_falls_back_to_person(self):
        # 1 token and 2 tokens both fall back to Person (confidence is
        # top/sum, so a lone Person score always reads 1.0).
        self.assertEqual(work7.recommend_type("Gondor", 1)[0], "Person")
        self.assertEqual(work7.recommend_type("John Smith", 1)[0], "Person")

    def test_no_signal_at_all_is_other_zero(self):
        # No capitals, no wordlist hits: the universal catch-all.
        self.assertEqual(work7.recommend_type("?? 123 ??", 5), ("Other", 0.0))
        self.assertEqual(work7.recommend_type("", 0), ("Other", 0.0))


class TestOrthoMerge(Work7TestCase):
    """``ortho_merge`` collapses case/diacritic variants into one canonical."""

    def test_variants_of_one_entity_collapse_with_summed_count(self):
        # Word-order + case variants of one entity: same norm_key bucket.
        entities = [
            {"display": "Ádám Wittek", "variants": ["Ádám Wittek", "Wittek Ádám"], "count": 3},
            {"display": "WITTEK ADAM", "variants": ["WITTEK ADAM"], "count": 2},
        ]
        canon = work7.ortho_merge(entities)
        self.assertEqual(len(canon), 1, "all spellings fold to one key")
        (only,) = canon
        self.assertEqual(only["count"], 5, "counts are summed")
        self.assertEqual(only["status"], "active")
        # pick_display prefers the diacritic-bearing, non-ALLCAPS spelling, so
        # "Wittek Ádám" is the canonical. The alias filter drops variants that
        # fold identically to it (pure case variants like "WITTEK ADAM" are
        # therefore NOT aliases); the word-order variant folds differently and
        # IS kept as an orthographic alias.
        self.assertEqual(only["canonical"], "Wittek Ádám")
        forms = {a["form"] for a in only["aliases"]}
        self.assertEqual(forms, {"Ádám Wittek"})
        for alias in only["aliases"]:
            self.assertEqual(alias["kind"], "orthographic")

    def test_distinct_entities_stay_separate(self):
        entities = [
            {"display": "Adam Wittek", "variants": ["Adam Wittek"], "count": 2},
            {"display": "Budapest", "variants": ["Budapest"], "count": 7},
        ]
        canon = work7.ortho_merge(entities)
        self.assertEqual(len(canon), 2)
        ids = {e["id"] for e in canon}
        self.assertEqual(ids, {"adam-wittek", "budapest"})

    def test_output_is_count_sorted(self):
        entities = [
            {"display": "rare guy", "variants": ["rare guy"], "count": 1},
            {"display": "Team Bravo", "variants": ["Team Bravo"], "count": 9},
        ]
        canon = work7.ortho_merge(entities)
        self.assertEqual(canon[0]["canonical"], "Team Bravo", "most-frequent first")

    def test_orthographic_aliases_are_identity_relations(self):
        entities = [
            {"display": "Ádám Wittek", "variants": ["Ádám Wittek", "Wittek Ádám"], "count": 4}
        ]
        (only,) = work7.ortho_merge(entities)
        for alias in only["aliases"]:
            self.assertEqual(alias["kind"], "orthographic")
            self.assertEqual(alias["relation"], "identity")


class TestLoadEntities(Work7TestCase):
    """``load_entities`` skips malformed lines and defaults variants."""

    def test_malformed_and_empty_lines_are_skipped(self):
        path = self.tmp / "entities.jsonl"
        path.write_text(
            '{"display": "Adam Wittek", "count": 2}\nnot-json{{{\n\n{"no_display": true}\n',
            encoding="utf-8",
        )
        recs = list(work7.load_entities(path))
        self.assertEqual(len(recs), 1, "only the well-formed, display-bearing line survives")
        self.assertEqual(recs[0]["display"], "Adam Wittek")
        self.assertEqual(recs[0]["count"], 2)

    def test_variants_default_to_the_display(self):
        path = self.tmp / "e.jsonl"
        path.write_text(json.dumps({"display": "Solo Person", "count": 1}) + "\n", encoding="utf-8")
        (rec,) = list(work7.load_entities(path))
        self.assertEqual(rec["variants"], ["Solo Person"])


class TestVariantSim(Work7TestCase):
    """``_variant_sim`` scores token-level near-duplicate forms."""

    def test_identical_forms_score_one(self):
        self.assertEqual(work7._variant_sim("adam wittek", "adam wittek"), 1.0)

    def test_desuffixed_variant_scores_high(self):
        # "witteks" vs "wittek" share a de-suffix stem -> similarity 1.0.
        self.assertGreaterEqual(work7._variant_sim("adam witteks", "adam wittek"), 0.6)

    def test_unrelated_forms_score_zero(self):
        self.assertEqual(work7._variant_sim("adam wittek", "budapest clocktower"), 0.0)

    def test_empty_side_scores_zero(self):
        self.assertEqual(work7._variant_sim("", "adam wittek"), 0.0)

    def test_threshold_boundary_propose_fuzzy(self):
        canon = [
            self._canon("Adam Wittek", count=5),
            self._canon("Adam Witteks", count=3),
            self._canon("Totally unrelated", count=4),
        ]
        proposals = work7.propose_fuzzy(canon, threshold=0.6)
        self.assertEqual(len(proposals), 1, "exactly the near-duplicate pair is proposed")
        (p,) = proposals
        self.assertEqual(p["relation"], "aka")
        # The higher-count entity ("Adam Wittek", 5) is the target.
        self.assertEqual(p["target"], work7.slug("Adam Wittek"))
        # A threshold above the true similarity yields nothing.
        self.assertEqual(work7.propose_fuzzy(canon, threshold=1.1), [])

    def test_threshold_boundary_variant_sim(self):
        # Token Jaccard: a={adam,wittek}, b={adam,wittek,x} -> 2/3.
        self.assertAlmostEqual(work7._variant_sim("adam wittek", "adam wittek x"), 2 / 3, places=2)


class TestProposeStructural(Work7TestCase):
    """``propose_structural`` reads quoted-dash and arrow mappings."""

    def test_quoted_dash_yields_member_proposal(self):
        texts = ['"Bravo" - Adam Wittek said so']
        proposals = work7.propose_structural(texts, [])
        self.assertTrue(proposals, "a quoted-dash mapping is proposed")
        (p,) = proposals
        self.assertEqual(p["relation"], "member")
        self.assertIn("Bravo", p["alias"])
        self.assertIn("Adam Wittek", p["target_alias"])

    def test_arrow_with_multitoken_target_survives(self):
        texts = ["Bravo → Adam Wittek"]
        proposals = work7.propose_structural(texts, [])
        self.assertTrue(proposals)
        self.assertTrue(all("Adam Wittek" in p["target_alias"] for p in proposals))

    def test_arrow_with_single_token_target_is_dropped(self):
        # "Bravo -> Barkuni" (a Jira project-code assignment) must NOT propose.
        texts = ["Bravo -> Barkuni"]
        proposals = work7.propose_structural(texts, [])
        self.assertEqual(proposals, [])

    def test_self_mapping_is_dropped_and_duplicates_deduped(self):
        texts = ["'X' - X", "'Bravo' - Adam Wittek", "'Bravo' - Adam Wittek"]
        proposals = work7.propose_structural(texts, [])
        forms = {(p["alias"], p["target_alias"]) for p in proposals}
        self.assertFalse(any(a == b for a, b in forms), "self-maps are dropped")
        # The repeated pair is deduped into one proposal with a summed count.
        bravo = [p for p in proposals if "Bravo" in p["alias"]]
        self.assertEqual(len(bravo), 1)
        self.assertEqual(bravo[0]["count"], 2)


class TestProposeCooccur(Work7TestCase):
    """``propose_cooccur`` links same-type canons that recur together."""

    def test_repeated_cooccurrence_proposes_aka(self):
        canon = [
            self._canon("Adam Wittek", count=9, type_="Person"),
            self._canon("Wittek Adam", count=4, type_="Person"),
        ]
        # Both surfaces must literally recur together in the answers.
        texts = ["Adam Wittek also known as Wittek Adam"] * 4
        proposals = work7.propose_cooccur(texts, canon, min_cooc=3)
        self.assertEqual(len(proposals), 1)
        self.assertEqual(proposals[0]["relation"], "aka")

    def test_type_mismatch_never_links(self):
        canon = [
            self._canon("Adam Wittek", count=9, type_="Person"),
            self._canon("Budapest", count=9, type_="Place"),
        ]
        # Force co-occurrence, then check the type-aware filter drops it.
        texts = ["Adam Wittek in Budapest"] * 5
        proposals = work7.propose_cooccur(texts, canon, min_cooc=3)
        self.assertEqual(proposals, [], "cross-type pairs are never proposed")


class TestAddSceneEntities(Work7TestCase):
    """``add_scene_entities`` promotes frequent n-grams to Scene canonicals."""

    def test_frequent_multiword_candidates_become_scene_entries(self):
        path = self._write_lines(
            "candidates.jsonl",
            [
                {"ngram": "night time", "n": 2, "count": 5},
                {"ngram": "rare thing", "n": 2, "count": 1},
                {"ngram": "single", "n": 1, "count": 99},
            ],
        )
        canon = work7.add_scene_entities(path, [], min_count=2)
        self.assertEqual(len(canon), 1, "only the frequent, multi-word n-gram is promoted")
        (scene,) = canon
        self.assertEqual(scene["canonical"], "night-time")

    def test_missing_or_empty_candidate_path_returns_unchanged(self):
        canon = [self._canon("Adam Wittek")]
        self.assertEqual(work7.add_scene_entities(None, canon, min_count=2), canon)
        self.assertEqual(work7.add_scene_entities(str(self.tmp / "nope.jsonl"), canon, 2), canon)

    def test_existing_entity_is_not_duplicated_as_a_scene(self):
        path = self._write_lines("c.jsonl", [{"ngram": "night time", "n": 2, "count": 5}])
        canon = [self._canon("night time", count=3, type_="Person")]
        out = work7.add_scene_entities(path, canon, min_count=2)
        self.assertEqual(len(out), 1, "the fold-duplicate scene is not re-added")


class TestAttachProposals(Work7TestCase):
    """``attach_proposals`` fills the review queue, never ``aliases``."""

    def test_proposal_lands_in_proposed_aka_not_aliases(self):
        canon = [self._canon("Adam Wittek", count=5)]
        proposals = [
            {"alias": "Bravo", "target_alias": "Adam Wittek", "relation": "member", "evidence": "x"}
        ]
        out, attached = work7.attach_proposals(canon, proposals)
        self.assertEqual(attached, 1)
        (ent,) = out
        self.assertEqual(ent["aliases"], [], "proposals never auto-confirm into aliases")
        self.assertEqual(len(ent["proposed_aka"]), 1)
        self.assertEqual(ent["proposed_aka"][0]["form"], "Bravo")

    def test_duplicate_proposal_forms_are_deduped_in_the_review_queue(self):
        # attach_proposals dedupes against forms already queued (or already
        # aliased) on the target: the second identical "Bravo" proposal is
        # dropped. (Self-mapping proposals are filtered at the *proposer*
        # layer -- propose_structural drops fold(x) == fold(y) -- not here.)
        canon = [self._canon("Adam Wittek", count=5)]
        proposals = [
            {"alias": "Bravo", "target_alias": "Adam Wittek", "relation": "member"},
            {"alias": "Bravo", "target_alias": "Adam Wittek", "relation": "member"},
        ]
        out, attached = work7.attach_proposals(canon, proposals)
        (ent,) = out
        self.assertEqual(attached, 1)
        self.assertEqual(len(ent["proposed_aka"]), 1, "deduped to one review entry")
        self.assertEqual(ent["proposed_aka"][0]["form"], "Bravo")

    def test_alias_already_on_the_entity_is_never_requeued(self):
        canon = [self._canon("Adam Wittek", count=5)]
        canon[0]["aliases"].append({"form": "Bravo", "kind": "aka", "by": "human"})
        proposals = [{"alias": "Bravo", "target_alias": "Adam Wittek", "relation": "member"}]
        out, attached = work7.attach_proposals(canon, proposals)
        self.assertEqual(attached, 0, "already-confirmed alias is not queued again")
        self.assertEqual(out[0]["proposed_aka"], [])

    def test_fuzzy_target_id_is_resolved(self):
        canon = [self._canon("Adam Wittek", count=5)]
        proposals = [{"alias": "Adam Witteks", "target": canon[0]["id"], "relation": "aka"}]
        out, attached = work7.attach_proposals(canon, proposals)
        self.assertEqual(attached, 1)
        self.assertEqual(len(out[0]["proposed_aka"]), 1)


class TestFinalize(Work7TestCase):
    """``finalize`` drops empty canons, sorts, and optionally backs up aka."""

    def test_empty_canons_are_dropped(self):
        canon = [
            self._canon("Empty Person", count=0),
            self._canon("Real Person", count=2),
        ]
        out = work7.finalize(canon, backup=False, repo_root=self.tmp)
        self.assertEqual([e["canonical"] for e in out], ["Real Person"])

    def test_backup_writes_curated_aka_file(self):
        canon = [
            self._canon(
                "Adam Wittek",
                count=2,
                aliases=[{"form": "Bravo", "kind": "aka", "relation": "member"}],
            ),
            self._canon("No Aka Here", count=1),
        ]
        out = work7.finalize(canon, backup=True, repo_root=self.tmp)
        self.assertEqual([e["canonical"] for e in out], ["Adam Wittek", "No Aka Here"])
        backup = self.tmp / "aliases.curated.json"
        self.assertTrue(backup.is_file(), "the backup file is written")
        aka = json.loads(backup.read_text())
        self.assertEqual(len(aka), 1)
        self.assertEqual(aka[0]["canonical"], "Adam Wittek")


class TestBuildAliasIndexAndResolve(Work7TestCase):
    """The resolution chain: variants fold to canonical; unknowns stay unresolved."""

    def _registry(self):
        return [
            {
                "id": "adam-wittek",
                "canonical": "Ádám Wittek",
                "type": "Person",
                "count": 5,
                "status": "active",
                "aliases": [
                    {"form": "wittek adam", "kind": "orthographic", "relation": "identity"},
                    {"form": "bravo", "kind": "aka", "relation": "member", "by": "human"},
                    {"form": "proposedonly", "kind": "aka", "relation": "member"},
                ],
                "proposed_aka": [{"form": "notyet", "kind": "aka"}],
            },
            {
                "id": "budapest",
                "canonical": "Budapest",
                "type": "Place",
                "count": 3,
                "status": "active",
                "aliases": [],
                "proposed_aka": [],
            },
        ]

    def test_all_variants_fold_to_the_canonical(self):
        single, multi = work7.build_alias_index(self._registry())
        # Single-word forms are indexed per token in ``single``.
        for form in ("Bravo", "bravo"):
            self.assertEqual(
                single.get(fold(form)),
                "adam-wittek",
                f"single-word variant {form!r} folds to the canonical id",
            )
        # Multi-word forms are whole-phrase entries in ``multi`` and must be
        # checked as phrases, not per token.
        multi_forms = {phrase: cid for phrase, cid, _ in multi}
        self.assertEqual(multi_forms.get("adam wittek"), "adam-wittek")
        self.assertEqual(multi_forms.get("wittek adam"), "adam-wittek")
        self.assertNotIn("proposedonly", multi_forms)
        # And resolving text that mentions each variant tags the canonical.
        # NOTE: multi-phrase matching lowercases the text but does not fold
        # diacritics, so only the plain-ASCII spellings match here.
        for text in ("Wittek Adam", "Bravo"):
            ids, _ = work7.resolve_image(text, single, multi)
            self.assertEqual(ids, ["adam-wittek"], f"{text!r} resolves to the canonical")

    def test_proposed_aka_forms_are_not_resolvable_yet(self):
        # A proposal is not yet a tag: it must not appear in the index at all.
        single, multi = work7.build_alias_index(self._registry())
        self.assertNotIn("notyet", single)
        # And resolving a text mentioning only the proposal resolves nothing.
        ids, unresolved = work7.resolve_image("only NotYet here", single, multi)
        self.assertEqual(ids, [])
        # The growth feed only captures proper-noun-ish tokens (capitalised or
        # diacritic-bearing), so "NotYet" surfaces as unresolved.
        self.assertEqual(unresolved, ["NotYet"])
        # A lowercase unknown token is not proper-noun-ish: ignored entirely.
        ids, unresolved = work7.resolve_image("only notyet here", single, multi)
        self.assertEqual(ids, [])
        self.assertEqual(unresolved, [])

    def test_deprecated_entity_is_excluded(self):
        reg = self._registry()
        reg.append(
            {
                "id": "dead",
                "canonical": "Deprecated Guy",
                "type": "Person",
                "count": 0,
                "status": "deprecated",
                "aliases": [],
                "proposed_aka": [],
            }
        )
        single, multi = work7.build_alias_index(reg)
        ids, unresolved = work7.resolve_image("Deprecated Guy", single, multi)
        self.assertNotIn("dead", ids)
        self.assertIn("Deprecated", unresolved)

    def test_resolve_image_matches_whole_phrase_multi_forms(self):
        single, multi = work7.build_alias_index(self._registry())
        ids, unresolved = work7.resolve_image("met wittek adam in budapest", single, multi)
        self.assertEqual(ids, ["adam-wittek", "budapest"], "both entities are tagged")
        self.assertEqual(unresolved, [])

    def test_resolve_image_leaves_unknown_proper_nouns_unresolved(self):
        single, multi = work7.build_alias_index(self._registry())
        # The growth feed captures proper-noun-ish unknown tokens (capitalised
        # or diacritic-bearing); lowercase unknown tokens are ignored.
        ids, unresolved = work7.resolve_image("someone Newguy was here", single, multi)
        self.assertEqual(ids, [], "nothing matches")
        self.assertEqual(unresolved, ["Newguy"], "the growth feed captures the unknown name")
        ids, unresolved = work7.resolve_image("someone newguy was here", single, multi)
        self.assertEqual(ids, [])
        self.assertEqual(unresolved, [], "lowercase unknowns are not proper-noun-ish")

    def test_short_forms_never_pollute_the_index(self):
        reg = self._registry()
        reg[0]["aliases"].append({"form": "ab", "kind": "orthographic", "relation": "identity"})
        single, multi = work7.build_alias_index(reg)
        self.assertNotIn("ab", single, "forms shorter than 3 folded chars are dropped")


class TestPromoteDemoteAlias(Work7TestCase):
    """Promotion is append-only and idempotent; demotion targets one form."""

    def test_promoting_a_queued_proposal_moves_it_to_aliases(self):
        ent = self._canon("Adam Wittek")
        ent["proposed_aka"] = [{"form": "Bravo", "kind": "aka", "relation": "member", "count": 2}]
        self.assertTrue(work7.promote_alias(ent, "Bravo"))
        self.assertEqual(ent["proposed_aka"], [], "the proposal left the review queue")
        self.assertEqual(len(ent["aliases"]), 1)
        (alias,) = ent["aliases"]
        self.assertEqual(alias["by"], "human")
        self.assertEqual(alias["kind"], "aka")

    def test_promoting_twice_does_not_duplicate(self):
        ent = self._canon("Adam Wittek")
        ent["proposed_aka"] = [{"form": "Bravo", "kind": "aka", "relation": "member"}]
        work7.promote_alias(ent, "Bravo")
        work7.promote_alias(ent, "Bravo")
        self.assertEqual(len(ent["aliases"]), 1, "promotion is idempotent")

    def test_promoting_an_unknown_form_creates_a_new_aka(self):
        ent = self._canon("Adam Wittek")
        ent["status"] = "deprecated"
        work7.promote_alias(ent, "Human Knowledge")
        forms = [a["form"] for a in ent["aliases"]]
        self.assertIn("Human Knowledge", forms)
        self.assertEqual(ent["status"], "active", "promotion reactivates a deprecated entity")

    def test_demote_marks_the_targeted_alias_deprecated(self):
        ent = self._canon("Adam Wittek")
        ent["aliases"] = [
            {"form": "Bravo", "kind": "aka", "relation": "member"},
            {"form": "Other", "kind": "aka", "relation": "member"},
        ]
        self.assertTrue(work7.demote_alias(ent, "Bravo"))
        by_form = {a["form"]: a for a in ent["aliases"]}
        self.assertEqual(by_form["Bravo"]["status"], "deprecated")
        self.assertNotIn("status", by_form["Other"], "only the targeted form is demoted")

    def test_demote_missing_form_returns_false(self):
        ent = self._canon("Adam Wittek")
        self.assertFalse(work7.demote_alias(ent, "nonexistent"))


if __name__ == "__main__":
    unittest.main()

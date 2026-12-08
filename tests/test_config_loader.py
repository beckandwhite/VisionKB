"""Behavioural tests for config_loader.py (issue #72).

Covers environment resolution, environment-name/path mapping, work
normalisation, and config bootstrap for the stdlib-only ``config_loader``
module. There is **no Ollama or Pillow dependency**: every filesystem access
is redirected into a per-test temp workspace by patching the module-level
``WORKSPACE_DIR`` / ``ROOT_CONFIG_PATH`` / ``TEMPLATE_PATH`` globals (the
``WORKSPACE_DIR``/``ROOT_CONFIG_PATH`` patch mirrors ``tests/test_integration.py``)
and by seeding a small hermetic ``config.template.json`` instead of the large
committed one.

Known security gap (documented, *not* fixed here -- this issue is test-only):
``config_loader`` performs **no** environment-name validation. ``env_dir`` /
``config_path_for`` simply join the name onto ``WORKSPACE_DIR``, so ``..``, an
absolute path, and a leading-dot name are all accepted and can steer the
pipeline's artifacts *outside* ``.workspace/``. The real guard lives in
``environment_admin.sh``'s ``validate_name`` (``[A-Za-z0-9._-]``), not in the
Python layer that ``backend.py`` / ``frontend.py`` call. ``TestEnvNamePathTraversal``
documents the current (escaping) behaviour and asserts the *desired* rejection
as ``expectedFailure`` cases, so the suite stays green until a
``validate_env_name`` seam is added -- tracked by the follow-up issue opened
alongside this PR. ``normalize_works`` *does* validate work names/scope/output,
and those negative cases pass.
"""

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import config_loader  # noqa: E402

# A minimal, hermetic template -- the single source of truth ``load_defaults()``
# reads. Kept small so the tests never depend on the committed TAG_LIST/models.
DEFAULT_TEMPLATE = {
    "ollama_base": "http://template:11434",
    "vision_model": "tmpl-model",
    "embed_model": "tmpl-embed",
    "source_dir": "/tmpl/source",
    "temp_dir": "/tmpl/tmp",
    "processed_limit": 0,
    "works": [],
}


class _ConfigLoaderCase:
    """Shared temp-workspace + global-patch setup for every test below.

    Not a ``TestCase`` itself, so the unittest loader does not collect it as a
    test source; the concrete ``Test*`` subclasses mix it in.
    """

    def setUp(self):
        self._tmp = Path(tempfile.mkdtemp(prefix="config-loader-"))
        self.addCleanup(shutil.rmtree, str(self._tmp), ignore_errors=True)

        self.workspace = self._tmp / ".workspace"
        self.workspace.mkdir()
        self.template = self._tmp / "config.template.json"
        self.write_template(DEFAULT_TEMPLATE)
        self.root_config = self.workspace / "config.json"

        # Redirect every filesystem target into the temp workspace.
        self._patchers = [
            mock.patch.object(config_loader, "WORKSPACE_DIR", self.workspace),
            mock.patch.object(config_loader, "ROOT_CONFIG_PATH", self.root_config),
            mock.patch.object(config_loader, "TEMPLATE_PATH", self.template),
        ]
        for patcher in self._patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

        # A host that happens to export OLLAMA_BASE_URL must not leak into the
        # "template value is kept" assertion.
        self._old_ollama = os.environ.get("OLLAMA_BASE_URL")
        os.environ.pop("OLLAMA_BASE_URL", None)
        self.addCleanup(self._restore_ollama)

    def tearDown(self):
        pass

    def _restore_ollama(self):
        if self._old_ollama is None:
            os.environ.pop("OLLAMA_BASE_URL", None)
        else:
            os.environ["OLLAMA_BASE_URL"] = self._old_ollama

    # -- helpers ----------------------------------------------------------
    def write_template(self, data):
        """(Re)write the seeded template that ``load_defaults()`` reads."""
        self.template.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")

    def seed_root_config(self, overrides=None):
        """Write ``.workspace/config.json`` with the template merged in."""
        data = dict(DEFAULT_TEMPLATE)
        if overrides:
            data.update(overrides)
        self.root_config.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        return data

    def seed_env_config(self, env, overrides=None):
        """Write ``.workspace/<env>/config.json`` for a named environment."""
        data = dict(DEFAULT_TEMPLATE)
        if overrides:
            data.update(overrides)
        path = self.workspace / env / "config.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        return data


class TestTemplateLoading(_ConfigLoaderCase, unittest.TestCase):
    """``load_defaults`` is the canonical schema source read from the template."""

    def test_load_defaults_returns_a_copy_of_the_template(self):
        first = config_loader.load_defaults()
        second = config_loader.load_defaults()
        self.assertEqual(first, DEFAULT_TEMPLATE)
        self.assertEqual(first, second)
        # A fresh dict each call -- mutating one must not affect the next.
        first["ollama_base"] = "mutated"
        self.assertEqual(config_loader.load_defaults()["ollama_base"], "http://template:11434")

    def test_load_defaults_non_object_template_raises(self):
        self.write_template([1, 2, 3])  # a JSON array, not an object
        with self.assertRaises(RuntimeError) as ctx:
            config_loader.load_defaults()
        self.assertIn("must be a JSON object", str(ctx.exception))

    def test_load_defaults_non_dict_string_raises(self):
        self.write_template(json.dumps("just a string"))
        with self.assertRaises(RuntimeError):
            config_loader.load_defaults()


class TestEnvPathMapping(_ConfigLoaderCase, unittest.TestCase):
    """``env_dir`` / ``config_path_for`` map a name to its directory / config."""

    def test_env_dir_root_sentinel(self):
        self.assertEqual(config_loader.env_dir(""), self.workspace)
        self.assertEqual(config_loader.env_dir(None), self.workspace)
        self.assertEqual(config_loader.env_dir(config_loader.DEFAULT_ENV), self.workspace)

    def test_config_path_for_root_sentinel(self):
        self.assertEqual(config_loader.config_path_for(""), self.root_config)
        self.assertEqual(config_loader.config_path_for(None), self.root_config)

    def test_env_dir_named(self):
        self.assertEqual(config_loader.env_dir("QA"), self.workspace / "QA")

    def test_config_path_for_named(self):
        self.assertEqual(config_loader.config_path_for("QA"), self.workspace / "QA" / "config.json")

    def test_env_dir_none_coerced_to_root(self):
        self.assertEqual(config_loader.env_dir(None), config_loader.env_dir(""))
        self.assertEqual(config_loader.config_path_for(None), config_loader.config_path_for(""))

    def test_available_environments_lists_named_only_sorted(self):
        self.seed_env_config("qa")
        self.seed_env_config("prd")
        self.seed_env_config("dev")
        self.assertEqual(config_loader.available_environments(), ["dev", "prd", "qa"])

    def test_available_environments_ignores_configless_and_root(self):
        # A subfolder without a config.json is not a selectable environment, and
        # the root itself is never listed.
        (self.workspace / "raw").mkdir()
        (self.workspace / "raw" / "notes.txt").write_text("not a config", encoding="utf-8")
        self.seed_env_config("qa")
        self.assertEqual(config_loader.available_environments(), ["qa"])

    def test_available_environments_empty_when_workspace_missing(self):
        with mock.patch.object(config_loader, "WORKSPACE_DIR", self._tmp / "nope"):
            self.assertEqual(config_loader.available_environments(), [])

    def test_available_environments_empty_for_empty_workspace(self):
        self.assertEqual(config_loader.available_environments(), [])


class TestLoadConfig(_ConfigLoaderCase, unittest.TestCase):
    """``load_config`` merges a present config over the template and validates it."""

    def test_present_config_merges_over_defaults(self):
        self.seed_root_config({"vision_model": "custom-model", "extra_key": "x"})
        config, env = config_loader.load_config("")
        self.assertEqual(env, "")
        self.assertEqual(config["vision_model"], "custom-model")  # overridden
        self.assertEqual(config["ollama_base"], "http://template:11434")  # inherited
        self.assertEqual(config["extra_key"], "x")  # added by the env config

    def test_non_object_config_raises(self):
        self.root_config.write_text("[1, 2, 3]\n", encoding="utf-8")
        with self.assertRaises(RuntimeError) as ctx:
            config_loader.load_config("")
        self.assertIn("must be a JSON object", str(ctx.exception))

    def test_missing_root_without_bootstrap_raises_actionable_error(self):
        with self.assertRaises(RuntimeError) as ctx:
            config_loader.load_config("", auto_bootstrap=False)
        message = str(ctx.exception)
        self.assertIn("is missing", message)
        self.assertIn("backend.py", message)

    def test_missing_named_without_bootstrap_lists_available(self):
        self.seed_env_config("QA2")  # so the "Available:" list is non-empty
        with self.assertRaises(RuntimeError) as ctx:
            config_loader.load_config("QA", auto_bootstrap=False)
        message = str(ctx.exception)
        self.assertIn("No config for environment", message)
        self.assertIn("QA", message)
        self.assertIn("Available", message)
        self.assertIn("QA2", message)

    def test_missing_named_with_bootstrap_inherits_root_source_dir(self):
        self.seed_root_config({"source_dir": "/root/src"})
        config, env = config_loader.load_config("QA", auto_bootstrap=True)
        self.assertEqual(env, "QA")
        self.assertEqual(config["source_dir"], "/root/src")
        written = json.loads((self.workspace / "QA" / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(written["source_dir"], "/root/src")

    def test_ollama_base_url_env_var_overrides_config(self):
        self.seed_root_config({"ollama_base": "http://from-config:11434"})
        with mock.patch.dict(os.environ, {"OLLAMA_BASE_URL": "http://host.docker.internal:11434"}):
            config, _ = config_loader.load_config("")
        self.assertEqual(config["ollama_base"], "http://host.docker.internal:11434")

    def test_ollama_base_url_absent_keeps_config_value(self):
        # setUp pops OLLAMA_BASE_URL, so the config's own value is retained.
        self.seed_root_config({"ollama_base": "http://from-config:11434"})
        config, _ = config_loader.load_config("")
        self.assertEqual(config["ollama_base"], "http://from-config:11434")

    def test_load_config_normalizes_works_and_rejects_invalid(self):
        self.seed_root_config({"works": [{"name": "w1", "scope": "bogus"}]})
        with self.assertRaises(ValueError):
            config_loader.load_config("")

    def test_load_config_normalizes_works_from_template_when_absent(self):
        # No "works" in the env config -> falls back to the template's (empty) set.
        self.seed_root_config()
        config, _ = config_loader.load_config("")
        self.assertEqual(config["works"], [])


class TestNormalizeWorks(_ConfigLoaderCase, unittest.TestCase):
    """``normalize_works`` validates and normalises per-source work definitions."""

    def test_defaults_are_applied(self):
        result = config_loader.normalize_works([{"name": "w1"}])
        self.assertEqual(len(result), 1)
        item = result[0]
        self.assertEqual(item["name"], "w1")
        self.assertEqual(item["scope"], "per_source")
        self.assertEqual(item["output"], "jsonl")
        self.assertEqual(item["handler"], "w1")  # handler defaults to the name
        self.assertTrue(item["enabled"])  # enabled defaults to True

    def test_handler_defaults_to_name(self):
        item = config_loader.normalize_works([{"name": "ocr"}])[0]
        self.assertEqual(item["handler"], "ocr")

    def test_explicit_enabled_false_is_preserved(self):
        item = config_loader.normalize_works([{"name": "w1", "enabled": False}])[0]
        self.assertFalse(item["enabled"])

    def test_duplicate_names_raise(self):
        with self.assertRaises(ValueError):
            config_loader.normalize_works([{"name": "w1"}, {"name": "w1"}])

    def test_whitespace_duplicate_names_raise(self):
        # "  w1  " strips to "w1" -> a duplicate of the first.
        with self.assertRaises(ValueError):
            config_loader.normalize_works([{"name": "w1"}, {"name": "  w1  "}])

    def test_empty_or_missing_name_raises(self):
        with self.assertRaises(ValueError):
            config_loader.normalize_works([{"name": ""}])
        with self.assertRaises(ValueError):
            config_loader.normalize_works([{"name": "   "}])
        with self.assertRaises(ValueError):
            config_loader.normalize_works([{"handler": "x"}])  # no name key at all

    def test_non_list_raises(self):
        for bad in ("notalist", 123, 3.14, {"name": "w1"}):
            with self.assertRaises(ValueError):
                config_loader.normalize_works(bad)

    def test_non_object_work_raises(self):
        with self.assertRaises(ValueError):
            config_loader.normalize_works(["w1"])
        with self.assertRaises(ValueError):
            config_loader.normalize_works([123])

    def test_invalid_scope_raises(self):
        with self.assertRaises(ValueError) as ctx:
            config_loader.normalize_works([{"name": "w1", "scope": "bogus"}])
        self.assertIn("invalid scope", str(ctx.exception))

    def test_invalid_output_raises(self):
        with self.assertRaises(ValueError) as ctx:
            config_loader.normalize_works([{"name": "w1", "output": "bogus"}])
        self.assertIn("invalid output", str(ctx.exception))

    def test_valid_scope_and_output_accepted(self):
        result = config_loader.normalize_works(
            [
                {"name": "a", "scope": "dataset", "output": "files"},
                {"name": "b", "scope": "dataset", "output": "none"},
                {"name": "c", "scope": "per_source", "output": "jsonl"},
            ]
        )
        self.assertEqual([w["name"] for w in result], ["a", "b", "c"])

    def test_none_uses_the_template_works(self):
        self.write_template(
            {**DEFAULT_TEMPLATE, "works": [{"name": "tmpl", "scope": "dataset", "output": "none"}]}
        )
        result = config_loader.normalize_works(None)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["name"], "tmpl")
        self.assertEqual(result[0]["scope"], "dataset")

    def test_empty_list_returns_empty(self):
        self.assertEqual(config_loader.normalize_works([]), [])


class TestBootstrap(_ConfigLoaderCase, unittest.TestCase):
    """``bootstrap_root_config`` / ``_root_source_dir`` / ``_bootstrap_env``."""

    def test_bootstrap_root_idempotent_when_present(self):
        original = self.seed_root_config({"vision_model": "existing", "source_dir": "/existing"})
        raw = self.root_config.read_text(encoding="utf-8")
        config = config_loader.bootstrap_root_config(source_dir="/ignored")
        self.assertEqual(config, original)  # existing config returned untouched
        self.assertEqual(config["source_dir"], "/existing")  # the new arg was ignored
        self.assertEqual(self.root_config.read_text(encoding="utf-8"), raw)  # file unchanged

    def test_bootstrap_root_materializes_from_template(self):
        self.assertFalse(self.root_config.is_file())
        config = config_loader.bootstrap_root_config(source_dir="/new/src")
        self.assertTrue(self.root_config.is_file())
        self.assertEqual(config["source_dir"], "/new/src")
        self.assertEqual(config["vision_model"], "tmpl-model")  # inherited from template
        on_disk = json.loads(self.root_config.read_text(encoding="utf-8"))
        self.assertEqual(on_disk["source_dir"], "/new/src")

    def test_bootstrap_root_uses_template_source_dir_when_none_and_not_tty(self):
        with mock.patch.object(config_loader.sys.stdin, "isatty", return_value=False):
            config = config_loader.bootstrap_root_config(source_dir=None)
        self.assertEqual(config["source_dir"], DEFAULT_TEMPLATE["source_dir"])

    def test_bootstrap_root_prompts_when_tty_and_no_source(self):
        with (
            mock.patch.object(config_loader.sys.stdin, "isatty", return_value=True),
            mock.patch("builtins.input", return_value="/prompted/src"),
        ):
            config = config_loader.bootstrap_root_config(source_dir=None)
        self.assertEqual(config["source_dir"], "/prompted/src")

    def test_bootstrap_root_interactive_false_skips_prompt_even_on_tty(self):
        with (
            mock.patch.object(config_loader.sys.stdin, "isatty", return_value=True),
            mock.patch("builtins.input", side_effect=AssertionError("must not prompt")),
        ):
            config = config_loader.bootstrap_root_config(source_dir=None, interactive=False)
        self.assertEqual(config["source_dir"], DEFAULT_TEMPLATE["source_dir"])

    def test_root_source_dir_reads_persisted_list_and_string(self):
        self.seed_root_config({"source_dir": ["/a", "/b"]})
        self.assertEqual(config_loader._root_source_dir(), "/a")  # first entry of the list
        self.seed_root_config({"source_dir": "/single"})
        self.assertEqual(config_loader._root_source_dir(), "/single")

    def test_root_source_dir_falls_back_to_template_when_missing(self):
        # No root config -> the template's source_dir wins.
        self.assertEqual(config_loader._root_source_dir(), DEFAULT_TEMPLATE["source_dir"])
        self.write_template({**DEFAULT_TEMPLATE, "source_dir": ["/t/a", "/t/b"]})
        self.assertEqual(config_loader._root_source_dir(), "/t/a")

    def test_bootstrap_env_inherits_root_source_dir_and_writes_file(self):
        self.seed_root_config({"source_dir": "/root/src"})
        config = config_loader._bootstrap_env("QA", config_loader.load_defaults())
        self.assertEqual(config["source_dir"], "/root/src")
        path = self.workspace / "QA" / "config.json"
        self.assertTrue(path.is_file())
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["source_dir"], "/root/src")

    def test_bootstrap_writes_no_stray_temp_files(self):
        self.seed_root_config({"source_dir": "/root/src"})
        config_loader._bootstrap_env("QA", config_loader.load_defaults())
        leftovers = [p.name for p in (self.workspace / "QA").iterdir() if p.name != "config.json"]
        self.assertEqual(leftovers, [], "no stray temp artifacts should remain")


class TestResolveEnvironment(_ConfigLoaderCase, unittest.TestCase):
    """``resolve_environment`` populates artifact paths and expands source dirs."""

    def test_artifact_paths_are_populated(self):
        self.seed_root_config({"source_dir": "/root/src"})
        env, config = config_loader.resolve_environment("")
        out = config["env_dir"]
        self.assertEqual(env, "")
        self.assertEqual(config["env_dir"], self.workspace)
        self.assertEqual(config["tracker_path"], out / "_tracker.json")
        self.assertEqual(config["annotations_path"], out / "_annotations.jsonl")
        self.assertEqual(config["db_path"], out / "wiki.db")
        self.assertEqual(config["thumbnails_dir"], out / "thumbnails")
        self.assertEqual(config["data_dir"], out)
        self.assertEqual(config["exports_dir"], out)

    def test_named_env_dir_is_a_subfolder(self):
        self.seed_root_config({"source_dir": "/root/src"})
        _, config = config_loader.resolve_environment("QA")
        self.assertEqual(config["env_dir"], self.workspace / "QA")
        self.assertEqual(config["tracker_path"], self.workspace / "QA" / "_tracker.json")

    def test_list_source_dir_is_expanded_element_wise(self):
        self.seed_root_config({"source_dir": ["~/a", "~/b"]})
        _, config = config_loader.resolve_environment("")
        self.assertEqual(
            config["source_dir"],
            [os.path.expanduser("~/a"), os.path.expanduser("~/b")],
        )

    def test_scalar_source_dir_is_wrapped_and_expanded(self):
        self.seed_root_config({"source_dir": "/plain/source"})
        _, config = config_loader.resolve_environment("")
        self.assertEqual(config["source_dir"], [os.path.expanduser("/plain/source")])

    def test_temp_dir_is_expanded(self):
        self.seed_root_config({"source_dir": "/plain/source", "temp_dir": "~"})
        _, config = config_loader.resolve_environment("")
        self.assertEqual(config["temp_dir"], os.path.expanduser("~"))

    def test_missing_root_with_bootstrap_creates_config(self):
        self.assertFalse(self.root_config.is_file())
        env, config = config_loader.resolve_environment("", auto_bootstrap=True)
        self.assertEqual(env, "")
        self.assertTrue(self.root_config.is_file())
        self.assertEqual(config["env_dir"], self.workspace)

    def test_missing_named_without_bootstrap_raises(self):
        with self.assertRaises(RuntimeError):
            config_loader.resolve_environment("QA", auto_bootstrap=False)

    def test_missing_named_with_bootstrap_creates_env(self):
        self.seed_root_config({"source_dir": "/root/src"})
        env, config = config_loader.resolve_environment("QA", auto_bootstrap=True)
        self.assertEqual(env, "QA")
        written = json.loads((self.workspace / "QA" / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(written["source_dir"], "/root/src")  # inherited from the root
        # resolve_environment expands source_dir into a list for the caller.
        self.assertEqual(config["source_dir"], [os.path.expanduser("/root/src")])


class TestEnvNamePathTraversal(_ConfigLoaderCase, unittest.TestCase):
    """Environment-name / path-traversal rejection -- the security-critical path.

    ISSUE #72 asks that ``..``, ``/`` (absolute), and a leading-dot name be
    *refused* and never escape ``.workspace/``. **They are not refused today:**
    ``config_loader`` performs no environment-name validation -- ``env_dir`` /
    ``config_path_for`` just join the name onto ``WORKSPACE_DIR`` -- so these
    names are accepted and can point the pipeline's artifacts outside
    ``.workspace/``. The real guard is ``environment_admin.sh``'s ``validate_name``
    (``[A-Za-z0-9._-]``), not this Python layer that ``backend.py``/``frontend.py``
    call.

    This is a KNOWN GAP, not a regression being masked. ``test_current_behavior_*``
    documents the escaping reality (passing today). The ``@unittest.expectedFailure``
    cases assert the *desired* rejection (a raise) so the suite stays green until a
    ``validate_env_name`` seam is added to ``config_loader`` -- they flip to real
    passes (and CI flags the now-unexpected success) when that seam lands. The
    follow-up issue opened alongside this PR tracks the fix.
    """

    def test_current_behavior_double_dot_escapes_workspace(self):
        # Characterization: '..' resolves to the parent of .workspace/ -- it escapes.
        self.assertNotEqual(
            config_loader.env_dir("..").resolve(),
            config_loader.WORKSPACE_DIR.resolve(),
        )

    def test_current_behavior_absolute_name_escapes_workspace(self):
        # An absolute name wins in a pathlib join and points outside entirely.
        escaped = config_loader.config_path_for("/etc/passwd")
        self.assertFalse(str(escaped).startswith(str(config_loader.WORKSPACE_DIR.resolve())))

    def test_current_behavior_leading_dot_accepted(self):
        # A leading-dot name is accepted -- a hidden subfolder under .workspace/.
        self.assertEqual(config_loader.env_dir(".hidden"), config_loader.WORKSPACE_DIR / ".hidden")

    @unittest.expectedFailure
    def test_desired_double_dot_is_rejected(self):
        with self.assertRaises((ValueError, RuntimeError)):
            config_loader.env_dir("..")
        with self.assertRaises((ValueError, RuntimeError)):
            config_loader.config_path_for("..")

    @unittest.expectedFailure
    def test_desired_absolute_name_is_rejected(self):
        with self.assertRaises((ValueError, RuntimeError)):
            config_loader.env_dir("/etc/passwd")
        with self.assertRaises((ValueError, RuntimeError)):
            config_loader.config_path_for("/etc/passwd")

    @unittest.expectedFailure
    def test_desired_leading_dot_is_rejected(self):
        with self.assertRaises((ValueError, RuntimeError)):
            config_loader.env_dir(".hidden")
        with self.assertRaises((ValueError, RuntimeError)):
            config_loader.config_path_for(".hidden")


if __name__ == "__main__":
    unittest.main()

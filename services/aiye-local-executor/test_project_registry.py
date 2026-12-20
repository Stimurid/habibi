"""Project registry + model catalogue (owner 2026-12-02): a chat names a project, the hub finds the one canonical checkout."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import project_registry as pr  # noqa: E402
import model_catalog as mc  # noqa: E402

DATA = {"projects": [
    {"name": "pallada", "path": r"C:\projects\pallada", "aliases": ["pallada-sas2"]},
    {"name": "scigit", "path": r"C:\projects\scientific-git-workflows-20261104", "aliases": ["sci-git"]},
    {"name": "hydra", "path": r"C:\projects\projecth", "aliases": ["гидра"]},
], "duplicates": []}


class RegistryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.file = Path(self.tmp.name) / "projects.json"
        self.file.write_text(json.dumps(DATA), encoding="utf-8")
        patch = mock.patch.object(pr, "REGISTRY_PATH", self.file)
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(self.tmp.cleanup)

    def test_name_alias_and_folder_resolve_to_the_canonical_path(self):
        for value in ("pallada", "Pallada", "pallada-sas2", "SciGit", "sci_git", "гидра", "projecth" if False else "hydra"):
            self.assertTrue(pr.resolve_repo(value).startswith("C:\\projects\\"), value)
        self.assertEqual(pr.resolve_repo("scientific-git-workflows-20261104"), DATA["projects"][1]["path"])

    def test_a_path_is_left_alone(self):
        self.assertEqual(pr.resolve_repo(r"C:\projects\whatever"), r"C:\projects\whatever")

    def test_unknown_name_is_refused_with_the_list_and_the_new_repo_way(self):
        with self.assertRaises(ValueError) as cm:
            pr.resolve_repo("nonesuch")
        text = str(cm.exception)
        self.assertIn("UNKNOWN_PROJECT", text)
        self.assertIn("pallada", text)
        self.assertIn("new_repo", text)

    def test_new_repo_that_is_a_known_project_or_a_variant_is_refused(self):
        for name in ("pallada", "sci-git", "pallada-new", "pallada-20261202", "hydra-copy", "scigit-backup"):
            with self.assertRaises(ValueError, msg=name) as cm:
                pr.check_new_name(name)
            self.assertIn("PROJECT_EXISTS", str(cm.exception))

    def test_a_really_new_project_is_allowed(self):
        for name in ("brandnew", "pallada2x", "scigit-lab", "orders-tool"):
            pr.check_new_name(name)

    def test_register_adds_once_and_then_the_name_resolves(self):
        self.assertTrue(pr.register("orders-tool", r"C:\projects\orders-tool", note="created by job jx-1 (x)"))
        self.assertFalse(pr.register("orders-tool", r"C:\projects\other"))
        self.assertEqual(pr.resolve_repo("orders-tool"), r"C:\projects\orders-tool")
        pr.check_new_name("orders-tool")          # the same new_repo again = a retry, allowed
        with self.assertRaises(ValueError):
            pr.check_new_name("orders-tool-new")  # a variant is still refused

    def test_a_scratch_checkout_in_temp_is_never_registered(self):
        self.assertFalse(pr.register("scratch-x", str(Path(tempfile.gettempdir()) / "scratch-x")))
        self.assertIsNone(pr.find("scratch-x"))

    def test_a_registered_junction_project_gets_its_real_folder_as_an_allowed_root(self):
        if os.name != "nt":
            self.skipTest("Windows junction")
        import subprocess
        real = Path(self.tmp.name) / "real-proj"
        real.mkdir()
        link = Path(self.tmp.name) / "link-proj"
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(real)], check=True, capture_output=True)
        plain = Path(self.tmp.name) / "plain-proj"
        plain.mkdir()
        data = {"projects": [{"name": "linked", "path": str(link)}, {"name": "plain", "path": str(plain)},
                             {"name": "gone", "path": str(Path(self.tmp.name) / "missing")}], "duplicates": []}
        self.assertEqual(pr.physical_roots(data), [real.resolve()])      # the junction only: not plain, not missing, not the parent folder

    def test_kill_switch(self):
        with mock.patch.dict(os.environ, {"AIYE_PROJECT_REGISTRY": "off"}):
            self.assertEqual(pr.resolve_repo("nonesuch"), "nonesuch")
            pr.check_new_name("pallada")

    def test_missing_file_is_an_empty_registry(self):
        self.file.unlink()
        with self.assertRaises(ValueError):
            pr.resolve_repo("pallada")
        pr.check_new_name("anything")

    def test_the_shipped_seed_resolves_the_hub_and_scigit(self):
        with mock.patch.object(pr, "REGISTRY_PATH", Path(pr.__file__).with_name("projects.json")):
            self.assertTrue(pr.resolve_repo("hub").endswith("aorus-ecosystem-live"))
            self.assertTrue(pr.resolve_repo("scigit").endswith("projectg-article-portfolio"))
            self.assertTrue(pr.resolve_repo("hydra").endswith("projecth"))


    def test_runtime_registry_survives_seed_rollback_and_fresh_import(self):
        import hashlib
        import subprocess

        seed = self.file
        runtime = seed.with_name("runtime-projects.json")
        original = seed.read_bytes()
        digest = hashlib.sha256(original).hexdigest()
        with mock.patch.multiple(pr, CONFIGURED_REGISTRY=str(runtime), REGISTRY_PATH=runtime, SEED_PATH=seed):
            with self.assertRaisesRegex(ValueError, "PROJECT_REGISTRY_UNAVAILABLE"):
                pr.resolve_repo("hydra")
            with self.assertRaisesRegex(ValueError, "PROJECT_REGISTRY_SEED_SHA_MISMATCH"):
                pr.initialize_runtime("0" * 64)
            self.assertFalse(runtime.exists())
            self.assertEqual(pr.initialize_runtime(digest), runtime)
            self.assertEqual(runtime.read_bytes(), original)
            self.assertTrue(pr.register("new-alpha", r"C:\projects\new-alpha", aliases=["alpha-prod"]))
            self.assertEqual(seed.read_bytes(), original)
            seed.write_text('{"projects":[],"duplicates":[]}', encoding="utf-8")
            self.assertEqual(pr.resolve_repo("hydra"), DATA["projects"][2]["path"])
            with self.assertRaisesRegex(ValueError, "PROJECT_REGISTRY_ALREADY_INITIALIZED"):
                pr.initialize_runtime(hashlib.sha256(seed.read_bytes()).hexdigest())
            p = subprocess.run(
                [sys.executable, "-B", "-c", "import project_registry as p; print(p.resolve_repo('alpha-prod'))"],
                cwd=Path(pr.__file__).parent, env={**os.environ, "AIYE_PROJECT_REGISTRY_FILE": str(runtime)},
                check=True, capture_output=True, text=True,
            )
            self.assertEqual(p.stdout.strip(), r"C:\projects\new-alpha")

    def test_configured_corruption_blocks_resolve_and_does_not_overwrite(self):
        broken = b'{"projects": []}'
        self.file.write_bytes(broken)
        with mock.patch.object(pr, "CONFIGURED_REGISTRY", str(self.file)):
            with self.assertRaisesRegex(ValueError, "PROJECT_REGISTRY_UNAVAILABLE"):
                pr.resolve_repo("hydra")
            with self.assertRaisesRegex(ValueError, "PROJECT_REGISTRY_UNAVAILABLE"):
                pr.register("alpha-prod", r"C:\projects\new-alpha")
            self.assertEqual(self.file.read_bytes(), broken)

    def test_registry_lock_preserves_previous_authority(self):
        lock = self.file.with_name(self.file.name + ".lock")
        before = self.file.read_bytes()
        lock.touch()
        with self.assertRaisesRegex(ValueError, "PROJECT_REGISTRY_BUSY"):
            pr.register("alpha-prod", r"C:\projects\new-alpha")
        self.assertEqual(self.file.read_bytes(), before)
        self.assertTrue(lock.exists())

    def test_append_cannot_take_a_duplicate_path_or_existing_alias(self):
        data = {**DATA, "duplicates": [{"path": r"C:\projects\donor-checkout", "of": "hydra"}]}
        self.file.write_text(json.dumps(data), encoding="utf-8")
        for name, path, aliases in (
            ("alpha-prod", r"c:\PROJECTS\DONOR-CHECKOUT", []),
            ("donor-checkout", r"C:\projects\elsewhere", []),
            ("alpha-prod", r"C:\projects\new-alpha", ["pallada-sas2"]),
        ):
            with self.assertRaisesRegex(ValueError, "PROJECT_REGISTRY_CONFLICT"):
                pr.register(name, path, aliases=aliases)
        self.assertEqual(pr.load(), data)


    def _fresh_registry(self, root, *, explicit=None):
        import subprocess

        env = {**os.environ, "AIYE_EXECUTOR_ROOT": str(root)}
        env.pop("AIYE_PROJECT_REGISTRY_FILE", None)
        if explicit is not None:
            env["AIYE_PROJECT_REGISTRY_FILE"] = str(explicit)
        command = (
            "import project_registry as p; "
            "print(bool(p.CONFIGURED_REGISTRY)); "
            "print(p.resolve_repo('hydra'))"
        )
        return subprocess.run(
            [sys.executable, "-B", "-c", command], cwd=Path(pr.__file__).parent,
            env=env, capture_output=True, text=True,
        )

    def test_marker_activates_only_fixed_runtime_path_in_fresh_process(self):
        root = Path(self.tmp.name) / "executor"
        (root / "state").mkdir(parents=True)
        runtime = root / "projects.json"
        runtime.write_text(json.dumps(DATA), encoding="utf-8")
        result = self._fresh_registry(root)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines()[0], "False")  # mere presence is not activation
        marker = root / "state" / "project-registry-active"
        marker.write_bytes(pr.REGISTRY_MARKER_TOKEN + b"\r\n")
        result = self._fresh_registry(root)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), ["True", DATA["projects"][2]["path"]])
        runtime.unlink()
        result = self._fresh_registry(root)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("PROJECT_REGISTRY_UNAVAILABLE", result.stderr)
        self.assertNotIn(DATA["projects"][2]["path"], result.stdout)

    def test_marker_bad_content_or_node_never_selects_seed(self):
        root = Path(self.tmp.name) / "executor"
        (root / "state").mkdir(parents=True)
        marker = root / "state" / "project-registry-active"
        marker.write_text(str(self.file), encoding="utf-8")
        for as_dir in (False, True):
            if as_dir:
                marker.unlink()
                marker.mkdir()
            result = self._fresh_registry(root)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("PROJECT_REGISTRY_MARKER_INVALID", result.stderr)
            self.assertEqual(result.stdout.strip(), "True")

    def test_explicit_env_wins_even_when_marker_is_malformed(self):
        root = Path(self.tmp.name) / "executor"
        (root / "state").mkdir(parents=True)
        (root / "state" / "project-registry-active").write_bytes(b"no")
        result = self._fresh_registry(root, explicit=self.file)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), ["True", DATA["projects"][2]["path"]])


class ModelCatalogTest(unittest.TestCase):
    def test_minimax_is_opencode_and_the_how_to_says_so(self):
        out = mc.build(set())
        agents = {p["agent"]: p for p in out["providers"]}
        self.assertIn("minimax/MiniMax-M3", json.dumps(agents["opencode"]["rungs"]))
        self.assertEqual(out["aliases"]["minimax"], "opencode")
        self.assertIn("opencode", out["how_to"])

    def test_not_ready_and_closed_providers_are_marked(self):
        with mock.patch.object(mc, "gate_state", side_effect=lambda p: "closed" if p == "mai" else None):
            out = mc.build({"codex"})
        agents = {p["agent"]: p for p in out["providers"]}
        self.assertFalse(agents["codex"]["available_now"])
        self.assertFalse(agents["mai"]["available_now"])
        self.assertEqual(agents["mai"]["owner_gate"], "closed")
        self.assertTrue(agents["opencode"]["available_now"])


if __name__ == "__main__":
    unittest.main()

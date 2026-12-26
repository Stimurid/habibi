"""Project lists reconciliation (owner 2026-12-24): Proteus aliases in find, auto-registration at first order, daily drift scan."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import project_registry as pr  # noqa: E402
import registry_sync as rs  # noqa: E402


def write(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")


class WorldTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.world = self.tmp / "entities"
        self.pj = self.tmp / "projects"
        for name in ("protected-agent-kit", "newproj", "_clone", "other"):
            (self.pj / name / ".git").mkdir(parents=True)
        for name, slug in (("protected-agent-kit", "Agentum"), ("newproj", "newproj"), ("_clone", "_clone"), ("other", "someone-else")):
            (self.pj / name / ".git" / "config").write_text(f'[remote "origin"]\n\turl = https://github.com/OWNER/{slug}.git\n', encoding="utf-8")
        write(self.world / "entity.agentum" / "identity.json", {"display_name": "Agentum", "aliases": ["Агентум", "protected-agent-kit"]})
        write(self.world / "entity.agentum" / "projects.json", {"projects": [{"project_path": str(self.pj / "protected-agent-kit")}]})
        write(self.world / "entity.project.newproj" / "identity.json", {"display_name": "newproj", "aliases": []})
        self.file = self.tmp / "registry.json"
        self.data = {"projects": [{"name": "protected-agent-kit", "path": str(self.pj / "protected-agent-kit"), "aliases": [],
                                   "proteus": "", "confirmed": True}], "duplicates": []}
        write(self.file, self.data)
        for p in (mock.patch.object(pr, "REGISTRY_PATH", self.file), mock.patch.dict("os.environ", {"AIYE_WORLD_ENTITIES": str(self.world)})):
            p.start()
            self.addCleanup(p.stop)

    def test_name_unknown_to_registry_but_known_to_world_finds_the_project(self):
        self.assertIsNone(pr.find("Агентум", self.data))
        self.assertEqual(pr.checkout_identity("Агентум", self.data)["name"], "protected-agent-kit")
        self.assertIsNone(pr.checkout_identity("никто", self.data))

    def test_ambiguous_world_name_is_not_guessed(self):
        write(self.world / "entity.other" / "identity.json", {"display_name": "Agentum"})
        write(self.world / "entity.other" / "projects.json", {"projects": [{"project_path": str(self.pj / "other")}]})
        data = {"projects": self.data["projects"] + [{"name": "other", "path": str(self.pj / "other"), "confirmed": True}], "duplicates": []}
        self.assertIsNone(pr.find_via_world("Agentum", data))

    def test_auto_register_only_plain_project_checkouts(self):
        with mock.patch.object(pr, "CONFIGURED_REGISTRY", str(self.file)), mock.patch.object(pr, "_runtime_path", return_value=self.file), \
                mock.patch.object(pr, "_registry_data", side_effect=lambda raw, strict: json.loads(raw)), \
                mock.patch.object(pr.tempfile, "gettempdir", return_value=r"Z:\nowhere"):
            root = str(self.pj)
            self.assertTrue(pr.auto_register_checkout(str(self.pj / "newproj"), root))
            self.assertFalse(pr.auto_register_checkout(str(self.pj / "newproj"), root))      # already there
            self.assertFalse(pr.auto_register_checkout(str(self.pj / "_clone"), root))       # task clone
            self.assertFalse(pr.auto_register_checkout(str(self.pj / "other"), root))        # origin is another repo
            self.assertFalse(pr.auto_register_checkout(str(self.tmp), root))                 # not a project folder
        row = [p for p in json.loads(self.file.read_text(encoding="utf-8"))["projects"] if p["name"] == "newproj"][0]
        self.assertEqual(row["proteus"], "entity.project.newproj")
        self.assertTrue(row["note"].startswith("auto-registered"))

    def test_backlog_report_lists_missing_backlog_plan_and_stage(self):
        for name in ("a", "b", "c"):
            (self.pj / name / "docs").mkdir(parents=True)
        (self.pj / "b" / "docs" / "BACKLOG.md").write_text("- [ ] B-1 x\n- [ ] B-2 y · Этап: A1\n", encoding="utf-8")
        (self.pj / "c" / "docs" / "BACKLOG.md").write_text("- [ ] C-1 x · Этап: A1\n", encoding="utf-8")
        (self.pj / "c" / "docs" / "PLAN.md").write_text("# plan\n", encoding="utf-8")
        cfg = {"kind": "git", "file": "docs/BACKLOG.md"}
        data = {"projects": [{"name": "a", "path": str(self.pj / "a")}, {"name": "b", "path": str(self.pj / "b"), "backlog": cfg},
                             {"name": "c", "path": str(self.pj / "c"), "backlog": cfg}], "duplicates": []}
        self.assertEqual(rs.backlog_report(data, set()),
                         {"projects_without_backlog": ["a"], "projects_without_plan": ["b"], "tasks_without_stage": {"b": ["B-1"]}})

    def test_scan_reports_drift_and_changes_nothing(self):
        before = self.file.read_text(encoding="utf-8")
        res = rs.scan(self.data, projects_root=self.pj, world=self.world,
                      repos=[{"name": "Agentum"}, {"name": "brandnew"}, {"name": "backup-x"}, {"name": "old", "isArchived": True}])
        self.assertEqual(res["unregistered_folders"], ["newproj"])
        self.assertEqual(res["unregistered_repos"], ["brandnew"])
        self.assertEqual(res["hub_project_empty_proteus_link"], ["protected-agent-kit"])
        self.assertEqual(self.file.read_text(encoding="utf-8"), before)


if __name__ == "__main__":
    unittest.main()

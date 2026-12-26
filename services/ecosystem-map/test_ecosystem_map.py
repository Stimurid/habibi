import json, os, sys, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
import collectors as C
import server as S


class Parsers(unittest.TestCase):
    def test_tailscale(self):
        js = {"Self": {"HostName": "aorustim", "Online": True, "OS": "windows", "TailscaleIPs": ["100.1.1.1"]},
              "Peer": {"k": {"HostName": "laptop2", "Online": False, "LastSeen": "x", "TailscaleIPs": ["100.2.2.2"]}}}
        d = C.parse_tailscale(js)
        self.assertTrue(d["aorustim"]["online"])
        self.assertFalse(d["laptop2"]["online"])
        self.assertEqual(d["laptop2"]["ip"], "100.2.2.2")

    def test_ss(self):
        t = ('LISTEN 0 4096 100.64.0.1%tailscale0:37388 0.0.0.0:*\n'
             'LISTEN 0 5 127.0.0.1:18131 0.0.0.0:* users:(("python",pid=73520,fd=3))\n'
             'LISTEN 0 4096 [::]:22 [::]:*\nLISTEN 0 4096 0.0.0.0:22 0.0.0.0:*\nESTAB junk\n')
        r = C.parse_ss(t)
        self.assertEqual([x["port"] for x in r], [22, 18131, 37388])
        self.assertEqual(r[1]["proc"], "python")
        self.assertEqual(r[2]["addr"], "100.64.0.1")

    def test_win_listen(self):
        t = json.dumps([{"port": 8765, "addr": "127.0.0.1", "proc": "python"}, {"port": 8765, "addr": "::", "proc": "python"}])
        self.assertEqual(len(C.parse_win_listen(t)), 1)
        self.assertEqual(C.parse_win_listen(""), [])
        self.assertEqual(C.parse_win_listen('{"port":1,"addr":"a","proc":null}')[0]["port"], 1)

    def test_linux_probe(self):
        t = "box\n##UP\nup 2 hours\n##PORTS\nLISTEN 0 5 0.0.0.0:80 0.0.0.0:*\n##DOCKER\nweb|Up 3 days\n##END\n"
        d = C.parse_linux_probe(t)
        self.assertEqual(d["hostname"], "box")
        self.assertEqual(d["uptime"], "up 2 hours")
        self.assertEqual(d["ports"][0]["port"], 80)
        self.assertEqual(d["containers"], [{"name": "web", "status": "Up 3 days"}])

    def test_win_probe(self):
        t = 'host=LAP\n##PORTS\n[{"port":22,"addr":"0.0.0.0","proc":"sshd"}]\n##TASKS\na,b\n##END\n'
        d = C.parse_win_probe(t)
        self.assertEqual(d["hostname"], "LAP")
        self.assertEqual(d["running_tasks"], ["a", "b"])
        self.assertEqual(d["ports"][0]["proc"], "sshd")

    def test_git_status(self):
        t = "# branch.oid abc\n# branch.head master\n# branch.ab +2 -1\n1 .M N... 100644 100644 100644 a b f\n? new\n"
        self.assertEqual(C.parse_git_status(t), {"branch": "master", "ahead": 2, "behind": 1, "dirty": 2})

    def test_gh(self):
        t = json.dumps([{"number": 5, "title": "T", "headRefName": "b", "isDraft": True}])
        self.assertEqual(C.parse_gh_prs(t)[0]["number"], 5)
        self.assertEqual(C.parse_gh_prs(""), [])

    def test_slug(self):
        self.assertEqual(C.gh_slug("https://github.com/OWNER/aorus-ecosystem.git"), "OWNER/aorus-ecosystem")
        self.assertEqual(C.gh_slug("git@github.com:a/b.git"), "a/b")
        self.assertIsNone(C.gh_slug("https://example.com/x"))
        self.assertIsNone(C.gh_slug(None))

    def test_envelope_error(self):
        e = C.envelope("x", lambda: 1 / 0)
        self.assertFalse(e["ok"])
        self.assertIn("ZeroDivisionError", e["error"])

    def test_aliases(self):
        a = C.parse_proteus_aliases({"entities": [{"entity_id": "entity.x", "display_name": "X Thing", "aliases": ["Foo"]}]})
        self.assertEqual(a["foo"], "entity.x")
        self.assertEqual(a["x thing"], "entity.x")


class View(unittest.TestCase):
    def raw(self):
        env = lambda src, data, ok=True, t=1000.0, err=None: {"source": src, "read_at": t, "ok": ok, "error": err, "data": data}
        return {
            "proteus": env("proteus-index", {"aliases": {"aorus": "entity.aorus", "foo-proj": "entity.p"}}, t=0.0),
            "tailscale": env("tailscale status", {"aorustim": {"online": True, "ip": "1"}, "laptop2": {"online": False, "ip": "2"}}),
            "aorus_ports": env("ports", [{"port": 8765, "proc": "python", "addr": "x"}, {"port": 8791, "proc": "node", "addr": "x"}]),
            "aorus_tasks": env("tasks", [{"name": "AIYE-X", "state": "Running"}]),
            "host_lenovo": env("ssh lenovo", None, ok=False, err="ssh: timeout"),
            "projects": env("git", {"repos": [{"name": "foo-proj", "branch": "master", "ahead": 0, "behind": 0, "dirty": 0}, {"name": "zzz", "branch": "x", "ahead": 0, "behind": 0, "dirty": 1}], "service_dirs_count": 3}, t=900.0),
        }

    def test_view(self):
        cat = {"hosts": [{"id": "aorus", "label": "AORUS", "tailscale": "aorustim", "kind": "local-windows", "proteus": "AORUS"},
                         {"id": "lenovo", "label": "L", "tailscale": "laptop2", "kind": "ssh-windows", "proteus": None},
                         {"id": "ghost", "label": "G", "tailscale": "nohost", "kind": "ssh-linux", "proteus": None}],
               "services": [{"name": "hub", "host": "aorus", "port": 8765, "proteus": "AORUS"},
                            {"name": "gone", "host": "aorus", "port": 9, "proteus": None}]}
        v = S.build_view(cat, self.raw(), now=1030.0)
        h = {x["id"]: x for x in v["hosts"]}
        self.assertTrue(h["aorus"]["recognized"]["value"])
        self.assertFalse(h["lenovo"]["recognized"]["value"])
        self.assertFalse(h["lenovo"]["tailnet"]["online"])
        self.assertIsNone(h["ghost"]["tailnet"]["online"])
        self.assertFalse(h["lenovo"]["probe"]["ok"])
        self.assertEqual(h["lenovo"]["probe"]["error"], "ssh: timeout")
        self.assertNotIn("probe", h["ghost"])
        self.assertFalse(v["services"][1]["live"]["value"])  # порт не слушает
        self.assertEqual([u["port"] for u in v["unknown_ports"]], [8791])
        self.assertTrue(v["projects"][0]["recognized"]["value"])
        self.assertFalse(v["projects"][1]["recognized"]["value"])
        src = {s["key"]: s for s in v["sources"]}
        self.assertTrue(src["proteus"]["stale"] is False or src["proteus"]["age_s"] == 1030.0)
        self.assertFalse(src["tailscale"]["stale"])
        v2 = S.build_view(cat, self.raw(), now=1000.0 + 2500)
        self.assertTrue({s["key"]: s for s in v2["sources"]}["tailscale"]["stale"])

    def test_empty(self):
        v = S.build_view({"hosts": [], "services": []}, {}, now=1.0)
        self.assertEqual(v["projects"], [])


class Overlay(unittest.TestCase):
    """build_overlay проходит валидатор панели (копия live_overlay.py берётся из релиза)."""
    def validator(self):
        import importlib.util
        pth = Path(r"C:\Users\<user>\.aiye\ecology-workbench\releases\cw-pantheon-f65c79190afa\pantheon\src\server\live_overlay.py")
        override = os.environ.get("PANTHEON_OVERLAY_VALIDATOR_PATH")
        if override:
            pth = Path(override)
            self.assertTrue(pth.is_file(), "explicitly pinned panel validator is missing")
        if not pth.exists():
            self.skipTest("релиз панели не найден")
        spec = importlib.util.spec_from_file_location("lo", pth)
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        return m

    def view(self):
        v = View().raw()
        cat = {"hosts": [{"id": "aorus", "label": "AORUS", "tailscale": "aorustim", "kind": "local-windows", "proteus": "AORUS"},
                         {"id": "lenovo", "label": "L", "tailscale": "laptop2", "kind": "ssh-windows", "proteus": None}],
               "services": [{"name": "hub", "host": "aorus", "port": 8765, "proteus": "AORUS"}]}
        return S.build_view(cat, v, now=1030.0)

    def test_valid_and_spaces(self):
        import overlay as O
        from datetime import datetime, timezone
        doc = O.build_overlay(self.view(), 1030.0)
        out = self.validator().validate_overlay_document(doc, now=datetime.fromtimestamp(1100, timezone.utc))
        self.assertEqual(out["state"], "OBSERVED")
        self.assertEqual({i["space"] for i in out["items"]}, {"P1", "P2", "P5"})
        st = {i["id"]: i["status"] for i in out["items"]}
        self.assertEqual(st["host:lenovo"], "OFFLINE_IN_TAILNET")
        self.assertEqual(st["repo:zzz"], "DIRTY")
        self.assertEqual(st["repo:foo-proj"], "CLEAN")
        self.assertEqual(st["task:aorus:AIYE-X"], "RUNNING")

    def test_stale_rejected_by_panel(self):
        import overlay as O
        from datetime import datetime, timezone
        doc = O.build_overlay(self.view(), 1030.0)
        m = self.validator()
        with self.assertRaises(m.OverlayError):
            m.validate_overlay_document(doc, now=datetime.fromtimestamp(1000 + 40 * 3600, timezone.utc))

    def test_nothing_read_yet(self):
        import overlay as O
        self.assertIsNone(O.build_overlay({"sources": []}, 1.0))


if __name__ == "__main__":
    unittest.main()

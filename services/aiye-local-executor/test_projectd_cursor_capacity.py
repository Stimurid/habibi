"""ART-MODE-04 long prompts only on the locked local Cursor audit route."""
import unittest
import executor

class CursorCapacity(unittest.TestCase):
    def check(self, text, **override):
        spec=dict(agent="cursor", agent_locked=True, model="grok-4.7-medium",
                  mode="audit",kind="reasoning",role="analyze",ticket="ART-MODE-04",
                  prompt=text, tools=[], max_turns=1, max_seconds=300,
                  reason="independent_judge", own_share="Integration, evidence and checks")
        spec.update(override)
        executor._validate_prompt_capacity(spec, text, spec["agent"], "local", spec["mode"], spec["kind"])
        return spec

    def test_bounds(self):
        self.check("я"*200000, kind="extraction")
        for text in ("a"*270000,"я"*210000):
            self.assertEqual(self.check(text)["prompt"],text)
        for text in ("a"*270001,"я"*210001," "):
            with self.assertRaisesRegex(ValueError,"270000"):
                self.check(text)

    def test_default_is_unchanged(self):
        for patch in (dict(ticket="TEST"),dict(agent_locked=False),dict(kind="code"),
                      dict(model="auto"),dict(tools=["other"]),dict(repo="example")):
            with self.subTest(patch=patch), self.assertRaisesRegex(ValueError,"180000"):
                self.check("a"*180001,**patch)

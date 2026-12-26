import unittest
import indago_job as ij


class DirectCard(unittest.TestCase):
    def test_source_does_not_relaunch_hunt(self):
        card = dict(prompt="Исследование. Индаго S0002. Проверь источник.",
                    ticket="SWARM-KANBAN-V1-001", purpose="swarm:fsl-research-02:I2",
                    kind="reasoning", mode="audit", max_turns=1, direct=True, agent="mai")
        for agent in ("mai", "tyumgu"):
            self.assertEqual(ij.apply_intake(dict(card, agent=agent))["kind"], "reasoning")
        for change in (dict(organ="indago"), dict(purpose="research"), dict(kind=ij.KIND), dict(direct=False)):
            self.assertEqual(ij.apply_intake({**card, **change})["kind"], ij.KIND)

import json
import math
import random
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import power


class Power(unittest.TestCase):
    def test_the_variance_is_found_again(self):
        draw = random.Random(3)
        found = [{"run": "a", "task": task, "arm": arm, "cost": math.exp(task % 7 + draw.gauss(0, .3) + (arm == "y") * -.1)}
                 for task in range(400) for arm in "xy" for _ in range(3)]
        noise, free = power.within(found)
        self.assertEqual(free, 1600)
        self.assertAlmostEqual(math.sqrt(noise), .3, delta=.02)
        self.assertLess(power.between(found, "x", "y", noise), .01)

    def test_the_number_of_runs_gives_the_power(self):
        """Simulate the test with the calculated runs. It must find the effect in about 80 % of the cases."""
        draw, noise, effect = random.Random(5), .3 ** 2, .10
        tasks = power.runs(effect, noise, 0, 3) // 3
        hits = 0
        for _ in range(600):
            values = [math.log(1 - effect) + draw.gauss(0, math.sqrt(2 * noise / 3)) for _ in range(tasks)]
            mean = sum(values) / tasks
            error = math.sqrt(sum((v - mean) ** 2 for v in values) / (tasks - 1) / tasks)
            hits += abs(mean) > 1.96 * error
        self.assertAlmostEqual(hits / 600, .8, delta=.06)

    def test_rows_of_both_forms(self):
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, "C1.jsonl").write_text("\n".join(map(json.dumps, [
                {"task": "T1", "arm": "lean", "cost_usd": .5}, {"task": "T1", "arm": "lean", "cost": .6}, {"type": "x"}, 3])), encoding="utf-8")
            self.assertEqual([row["cost"] for row in power.rows(Path(folder))], [.5, .6])


if __name__ == "__main__":
    unittest.main()

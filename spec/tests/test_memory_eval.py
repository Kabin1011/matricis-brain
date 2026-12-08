import json
import os
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
QUESTIONS = os.path.join(REPO, "spec", "memory-eval", "questions.v0.jsonl")
KEYS = {"id", "lang", "kind", "question", "answer", "gold_source"}
KINDS = {"fact", "paraphrase", "who", "when", "why", "number"}


def load():
    with open(QUESTIONS, encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def headings(path):
    with open(path, encoding="utf-8") as handle:
        return {line.lstrip("#").strip() for line in handle if line.startswith("#")}


class MemoryEvalSet(unittest.TestCase):
    def test_sixty_questions_with_unique_ids(self):
        rows = load()
        self.assertEqual(len(rows), 60)
        self.assertEqual(len({row["id"] for row in rows}), 60)

    def test_fields_and_values(self):
        for row in load():
            with self.subTest(question=row.get("id")):
                self.assertEqual(set(row), KEYS)
                self.assertIn(row["lang"], {"en", "vi"})
                self.assertIn(row["kind"], KINDS)
                self.assertTrue(row["question"].strip())
                self.assertTrue(row["answer"].strip())

    def test_at_least_ten_vietnamese_questions(self):
        self.assertGreaterEqual(sum(1 for row in load() if row["lang"] == "vi"), 10)

    def test_gold_source_is_a_real_heading(self):
        for row in load():
            with self.subTest(question=row["id"]):
                path, _, heading = row["gold_source"].partition("#")
                full = os.path.join(REPO, path)
                self.assertTrue(os.path.isfile(full), path)
                self.assertIn(heading, headings(full))


if __name__ == "__main__":
    unittest.main()

"""Tests for the offline replay and scoring harness."""

import hashlib
import importlib.util
import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

ACTION_DIR = Path(__file__).resolve().parent


def load_module(name):
    spec = importlib.util.spec_from_file_location(name, ACTION_DIR / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


eval_review = load_module("eval_review")
extract_result = load_module("extract_result")

BASE = "a" * 40
HEAD = "b" * 40


def case(case_id, split="train", findings=()):
    return {"id": case_id, "base_sha": BASE, "head_sha": HEAD, "split": split,
            "expected_findings": [{"id": finding, "description": f"Bug {finding}"} for finding in findings]}


def comment(text, path="src/main.py", line=1):
    return {"path": path, "line": line, "side": "RIGHT", "body": text}


def write_run(root, cases, reviews, runs=3, model="openrouter/vendor/model-a", thinking="high"):
    """reviews: {case_id: [review dict, or None for a failed run]}"""
    run_dir = Path(root)
    run_dir.mkdir(parents=True, exist_ok=True)
    eval_review.write_json(run_dir / "dataset.json", {"cases": cases})
    eval_review.write_json(run_dir / "run.json", {
        "format": eval_review.RUN_FORMAT, "created_at": "2026-01-01T00:00:00+00:00",
        "model": model, "thinking": thinking, "runs": runs, "split": "all",
        "dataset": {"path": "dataset.json", "sha256": "d" * 64, "case_ids": [c["id"] for c in cases]},
        "review_md": {"mode": "none"}, "prompt_sha256": ["p" * 64],
    })
    for case_id, outcomes in reviews.items():
        for index, review in enumerate(outcomes, start=1):
            path = run_dir / "cases" / case_id / f"run-{index}"
            path.mkdir(parents=True)
            if review is None:
                record = {"status": "failed", "error": "synthetic", "duration_s": 5}
            else:
                eval_review.write_json(path / "review.json", dict(review, commit_id=HEAD))
                record = {"status": "ok", "event": review["event"], "duration_s": 10 * index,
                          "inline_findings": len(review["comments"]),
                          "usage": {"totalTokens": 1000 * index}}
            eval_review.write_json(path / "record.json", record)
    return run_dir


class KeywordJudge:
    """Matches an expected finding when its id appears in a reported finding."""

    def __init__(self):
        self.calls = 0

    def __call__(self, messages):
        self.calls += 1
        payload = json.loads(messages[1]["content"])
        matches = []
        for expected in payload["expected_findings"]:
            number = next((finding["number"] for finding in payload["reported_findings"]
                           if expected["id"] in finding["text"]), None)
            matches.append({"expected_id": expected["id"], "finding": number, "reason": "test"})
        return "```json\n" + json.dumps({"matches": matches}) + "\n```"


def review(event, *texts, body="Summary"):
    return {"event": event, "body": body, "comments": [comment(text) for text in texts]}


class DatasetTests(unittest.TestCase):
    def test_valid_dataset_normalizes_defaults(self):
        cases = eval_review.parse_dataset({"cases": [
            {"id": "pr-1", "base_sha": BASE, "head_sha": HEAD, "pr_number": 1,
             "expected_findings": [{"id": "pr-1-1", "description": " Double refund ", "path": "a.py"}]},
            {"id": "pr-2", "base_sha": BASE, "head_sha": HEAD, "split": "holdout", "expected_findings": []},
        ]})
        self.assertEqual(cases[0]["split"], "train")
        self.assertEqual(cases[0]["expected_findings"][0]["description"], "Double refund")
        self.assertEqual(cases[1]["split"], "holdout")

    def test_invalid_cases_are_rejected(self):
        good = {"id": "pr-1", "base_sha": BASE, "head_sha": HEAD, "expected_findings": []}
        for bad in (dict(good, base_sha="abc"), dict(good, split="test"), dict(good, id="../escape"),
                    dict(good, expected_findings=None), dict(good, pr_number=0),
                    dict(good, expected_findings=[{"id": "x", "description": ""}]),
                    dict(good, expected_findings=[{"id": "x", "description": "a"}, {"id": "x", "description": "b"}])):
            with self.subTest(bad=bad), self.assertRaises(eval_review.EvalError):
                eval_review.parse_dataset({"cases": [bad]})
        with self.assertRaises(eval_review.EvalError):
            eval_review.parse_dataset({"cases": [good, good]})

    def test_split_and_id_selection(self):
        cases = [case("a"), case("b", "holdout")]
        self.assertEqual([c["id"] for c in eval_review.select_cases(cases, "holdout")], ["b"])
        self.assertEqual([c["id"] for c in eval_review.select_cases(cases, "all", {"a"})], ["a"])
        with self.assertRaises(eval_review.EvalError):
            eval_review.select_cases(cases, "all", {"missing"})


class JudgeTests(unittest.TestCase):
    def test_parse_accepts_bare_or_fenced_complete_verdicts(self):
        verdict = '{"matches": [{"expected_id": "b", "finding": null}, {"expected_id": "a", "finding": 2}]}'
        for text in (verdict, "```json\n" + verdict + "\n```"):
            with self.subTest(text=text):
                self.assertEqual(eval_review.parse_judge_response(text, ["a", "b"], 2), {"a": 2, "b": None})

    def test_parse_rejects_incomplete_or_inconsistent_verdicts(self):
        entry = lambda expected_id, finding: {"expected_id": expected_id, "finding": finding}
        for matches in ([], [entry("a", 1)], [entry("a", 1), entry("b", 1)],
                        [entry("a", 1), entry("a", None), entry("b", None)],
                        [entry("a", 1), entry("b", None), entry("zzz", 2)],
                        [entry("a", 3), entry("b", None)], [entry("a", "1"), entry("b", None)],
                        [entry("a", 0), entry("b", None)], [{"expected_id": "a"}, entry("b", None)],
                        [entry("a", True), entry("b", None)]):
            with self.subTest(matches=matches), self.assertRaises(ValueError):
                eval_review.parse_judge_response(json.dumps({"matches": matches}), ["a", "b"], 2)
        complete = json.dumps({"matches": [entry("a", 1), entry("b", None)]})
        for text in ("no json", '{"matches": {}}', "Verdict: " + complete, complete + "\nDone.",
                     "```\n" + complete + "\n```", "```json\n" + complete + "\n```\n```json\n{}\n```"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                eval_review.parse_judge_response(text, ["a", "b"], 2)

    def test_only_p0_to_p2_findings_are_scored_and_summary_findings_stay_separate(self):
        long_body = "[P1] " + "evidence " * 1000
        findings = eval_review.findings_of({
            "event": "COMMENT",
            "body": "Two unlocated bugs.\n\n**[P1] Duplicate refund**: paid twice.\n### [P3] Style\n"
                    "[P2] Missing audit event: no record.",
            "comments": [comment("[P0] crash"), comment("[P3] nit"), comment("No severity"),
                         comment("  [P2] edge"), comment("**[P1] Bold title**"), comment("### [P2] Heading"),
                         comment("`[P0]` Code title"), comment(long_body)]})
        self.assertEqual([finding["severity"] for finding in findings],
                         ["P0", "P2", "P1", "P2", "P0", "P1", "P1", "P2"])
        self.assertEqual(findings[5]["text"], long_body)
        summary = [finding["text"] for finding in findings if finding["path"] is None]
        self.assertEqual(len(summary), 2)
        self.assertIn("Duplicate refund", summary[0])
        self.assertNotIn("Missing audit event", summary[0])
        self.assertIn("Missing audit event", summary[1])
        self.assertEqual(eval_review.findings_of(review("APPROVE")), [])

    def test_openrouter_judge_sends_fixed_request(self):
        captured = {}

        class Response(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def opener(request, timeout):
            captured.update(url=request.full_url, auth=request.get_header("Authorization"),
                            body=json.loads(request.data), timeout=timeout)
            return Response(json.dumps({"choices": [{"message": {"content": '{"matches": []}'}}]}).encode())

        judge = eval_review.openrouter_judge("openrouter/vendor/judge", "judge-key", opener=opener)
        self.assertEqual(judge([{"role": "user", "content": "x"}]), '{"matches": []}')
        self.assertEqual(captured["url"], "https://openrouter.ai/api/v1/chat/completions")
        self.assertEqual(captured["auth"], "Bearer judge-key")
        self.assertEqual(captured["body"]["model"], "vendor/judge")
        self.assertEqual(captured["body"]["temperature"], 0)

        for data in ({"choices": [{"message": {"content": None}}]}, {"choices": [{"message": {"content": ["x"]}}]},
                     {"choices": []}):
            fake = lambda request, timeout, data=data: Response(json.dumps(data).encode())
            with self.subTest(data=data), self.assertRaises(ValueError):
                eval_review.openrouter_judge("openrouter/vendor/judge", "judge-key", opener=fake)([])


class ScoringTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def standard_run(self, name="model-a", **kwargs):
        cases = [case("bug-train", "train", ["f1", "f2"]), case("bug-holdout", "holdout", ["f3"]),
                 case("ok-train", "train"), case("ok-holdout", "holdout")]
        reviews = {
            # f1 matched in 2 of 3 runs (caught); f2 in 1 of 3 (missed).
            "bug-train": [review("REQUEST_CHANGES", "[P1] f1", "[P2] f2"), review("REQUEST_CHANGES", "[P1] f1"),
                          review("COMMENT", "[P3] f1 only as a nit")],
            # f3 matched in 2 of 3 planned runs; the failed run counts as a miss.
            "bug-holdout": [review("REQUEST_CHANGES", "[P0] f3"), None, review("REQUEST_CHANGES", "[P2] f3")],
            "ok-train": [review("REQUEST_CHANGES", "[P1] false alarm", "[P2] another"), review("APPROVE"),
                         review("COMMENT", "[P3] style")],
            "ok-holdout": [review("APPROVE"), None, review("APPROVE")],
        }
        return write_run(self.root / name, cases, reviews, **kwargs)

    def test_majority_recall_noise_false_request_changes_and_splits(self):
        judge = KeywordJudge()
        score = eval_review.score_run_dir(self.standard_run(), judge, "openrouter/vendor/judge")
        metrics = score["metrics"]
        self.assertEqual((metrics["all"]["caught"], metrics["all"]["expected_findings"]), (2, 3))
        self.assertAlmostEqual(metrics["all"]["recall"], 2 / 3)
        self.assertEqual((metrics["train"]["caught"], metrics["train"]["expected_findings"]), (1, 2))
        self.assertEqual(metrics["holdout"]["recall"], 1.0)
        # Healthy reviews: 3 completed in train (3 inline findings), 2 in holdout (0).
        self.assertAlmostEqual(metrics["train"]["noise"], 1.0)
        self.assertAlmostEqual(metrics["holdout"]["noise"], 0.0)
        self.assertAlmostEqual(metrics["all"]["noise"], 3 / 5)
        self.assertEqual(metrics["all"]["false_request_changes"], 1)
        self.assertAlmostEqual(metrics["all"]["false_request_changes_rate"], 1 / 5)
        self.assertAlmostEqual(metrics["train"]["false_request_changes_rate"], 1 / 3)
        self.assertEqual(metrics["all"]["failed_reviews"], 2)
        self.assertEqual(score["judge_model"], "openrouter/vendor/judge")
        expected = {f["id"]: f for c in score["cases"] for f in c["expected"]}
        self.assertEqual((expected["f1"]["matched_runs"], expected["f1"]["caught"]), (2, True))
        self.assertEqual((expected["f2"]["matched_runs"], expected["f2"]["caught"]), (1, False))
        self.assertEqual((expected["f3"]["matched_runs"], expected["f3"]["caught"]), (2, True))
        # Healthy PRs and reviews without scored findings need no judge call.
        self.assertEqual(judge.calls, 4)
        self.assertIsNotNone(metrics["all"]["avg_duration_s"])
        self.assertIsNotNone(metrics["all"]["avg_total_tokens"])

    def test_half_of_the_runs_is_not_a_majority(self):
        run_dir = write_run(self.root / "even", [case("bug", findings=["f1"])], {"bug": [
            review("REQUEST_CHANGES", "[P1] f1"), review("REQUEST_CHANGES", "[P1] f1"),
            review("APPROVE"), review("APPROVE")]}, runs=4)
        score = eval_review.score_run_dir(run_dir, KeywordJudge(), "judge")
        self.assertFalse(score["cases"][0]["expected"][0]["caught"])
        self.assertEqual(score["metrics"]["all"]["recall"], 0.0)
        self.assertNotIn("holdout", score["metrics"])

    def test_judge_verdicts_are_cached_per_judge_model(self):
        run_dir = self.standard_run()
        first = KeywordJudge()
        eval_review.score_run_dir(run_dir, first, "judge-a")
        second = KeywordJudge()
        eval_review.score_run_dir(run_dir, second, "judge-a")
        self.assertEqual(second.calls, 0)
        eval_review.score_run_dir(run_dir, second, "judge-b")
        self.assertEqual(second.calls, first.calls)

    def test_invalid_judge_output_is_retried_then_reported(self):
        run_dir = write_run(self.root / "bad", [case("bug", findings=["f1"])],
                            {"bug": [review("REQUEST_CHANGES", "[P1] f1")]}, runs=1)
        calls = []
        judge = lambda messages: calls.append(1) or "not json"
        with self.assertRaisesRegex(eval_review.EvalError, "no valid verdict"):
            eval_review.score_run_dir(run_dir, judge, "judge")
        self.assertEqual(len(calls), 3)

    def test_incomplete_verdict_is_retried_and_never_cached(self):
        run_dir = write_run(self.root / "partial", [case("bug", findings=["f1", "f2"])],
                            {"bug": [review("REQUEST_CHANGES", "[P1] f1", "[P1] f2")]}, runs=1)
        judge = lambda messages: '{"matches": []}'
        with self.assertRaisesRegex(eval_review.EvalError, "no valid verdict"):
            eval_review.score_run_dir(run_dir, judge, "judge")
        self.assertFalse((run_dir / "cases" / "bug" / "run-1" / "judge.json").exists())

    def test_score_command_requires_an_openrouter_judge_model(self):
        self.standard_run()
        args = eval_review.parser().parse_args(["score", str(self.root), "--judge-model", "vendor/judge"])
        with self.assertRaisesRegex(eval_review.EvalError, "openrouter/model"):
            eval_review.command_score(args, judge=KeywordJudge())
        self.assertFalse((self.root / "model-a" / "score.json").exists())

    def test_score_command_writes_score_json_for_each_run_dir(self):
        self.standard_run("model-a")
        self.standard_run("model-b")
        args = eval_review.parser().parse_args(["score", str(self.root), "--judge-model", "openrouter/j"])
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(eval_review.command_score(args, judge=KeywordJudge()), 0)
        self.assertIn("Recall: 2 of 3 expected findings caught", output.getvalue())
        for name in ("model-a", "model-b"):
            self.assertEqual(json.loads((self.root / name / "score.json").read_text())["judge_model"], "openrouter/j")


class CompareTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.cases = [case("bug-1", "train", ["f1"]), case("bug-2", "holdout", ["f2"]), case("ok", "train")]

    def scored(self, name, reviews, model, judge="judge"):
        run_dir = write_run(self.root / name, self.cases, reviews, model=model)
        score = eval_review.score_run_dir(run_dir, KeywordJudge(), judge)
        eval_review.write_json(run_dir / "score.json", score)
        return score

    def test_leaderboard_deltas_matrix_and_flips(self):
        baseline = self.scored("baseline", {
            "bug-1": [review("REQUEST_CHANGES", "[P1] f1")] * 3,
            "bug-2": [review("APPROVE")] * 3,
            "ok": [review("REQUEST_CHANGES", "[P1] noise")] * 3,
        }, "openrouter/vendor/model-a")
        candidate = self.scored("candidate", {
            "bug-1": [review("APPROVE")] * 3,
            "bug-2": [review("REQUEST_CHANGES", "[P1] f2")] * 2 + [review("APPROVE")],
            "ok": [review("APPROVE")] * 3,
        }, "openrouter/vendor/model-b")
        report = eval_review.compare_scores([baseline, candidate])
        self.assertIn("Leaderboard", report)
        self.assertIn("openrouter/vendor/model-a", report)
        self.assertIn("Recall train", report)
        self.assertIn("Recall holdout", report)
        self.assertRegex(report, r"candidate\s+all\s+\+0 pts\s+-1\.00\s+-100 pts")
        self.assertRegex(report, r"candidate\s+train\s+-100 pts\s+-1\.00\s+-100 pts")
        self.assertRegex(report, r"candidate\s+holdout\s+\+100 pts\s+n/a\s+n/a")
        self.assertRegex(report, r"bug-1/f1\s+train\s+caught 3/3\s+missed 0/3")
        self.assertRegex(report, r"bug-2/f2\s+holdout\s+missed 0/3\s+caught 2/3")
        self.assertIn("newly caught: bug-2/f2; newly missed: bug-1/f1", report)
        self.assertNotIn("WARNING", report)

    def test_three_runs_and_mismatch_warnings(self):
        reviews = {"bug-1": [review("APPROVE")] * 3, "bug-2": [review("APPROVE")] * 3, "ok": [review("APPROVE")] * 3}
        first = self.scored("one", reviews, "openrouter/m1")
        second = self.scored("two", reviews, "openrouter/m2", judge="other-judge")
        third = dict(self.scored("three", reviews, "openrouter/m3"))
        third["config"] = dict(third["config"], dataset={"path": "x", "sha256": "e" * 64, "case_ids": ["bug-1"]})
        report = eval_review.compare_scores([first, second, third])
        self.assertIn("different judges", report)
        self.assertIn("different cases or splits", report)
        for model in ("openrouter/m1", "openrouter/m2", "openrouter/m3"):
            self.assertIn(model, report)

    def test_compare_command_loads_run_directories(self):
        reviews = {"bug-1": [review("APPROVE")] * 3, "bug-2": [review("APPROVE")] * 3, "ok": [review("APPROVE")] * 3}
        self.scored("one", reviews, "openrouter/m1")
        self.scored("two", reviews, "openrouter/m2")
        args = eval_review.parser().parse_args(["compare", str(self.root / "one"), str(self.root / "two" / "score.json")])
        with redirect_stdout(io.StringIO()) as output:
            eval_review.command_compare(args)
        self.assertIn("two vs one: newly caught: none; newly missed: none", output.getvalue())
        with self.assertRaises(eval_review.EvalError):
            eval_review.compare_scores([eval_review.load_scores([self.root / "one"])[0]])


class RunCommandTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        git = lambda *args: subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=T",
                                            "-c", "user.email=t@example.com", *args],
                                           check=True, capture_output=True, text=True).stdout.strip()
        git("init", "-q")
        (self.repo / "a.py").write_text("x = 1\n")
        git("add", "a.py")
        git("commit", "-qm", "base")
        self.base = git("rev-parse", "HEAD")
        (self.repo / "a.py").write_text("x = 2\n")
        git("commit", "-qam", "Change x")
        self.head = git("rev-parse", "HEAD")
        self.dataset = self.root / "dataset.json"
        self.dataset.write_text(json.dumps({"cases": [
            {"id": "pr-7", "pr_number": 7, "base_sha": self.base, "head_sha": self.head,
             "expected_findings": [{"id": "pr-7-1", "description": "x changed"}]},
            {"id": "pr-8", "base_sha": self.base, "head_sha": self.head, "split": "holdout",
             "title": "Given title", "body": "Given body", "expected_findings": []},
        ]}))
        self.calls = []
        self.template_sha = None

    def launcher(self, environment, repo):
        self.calls.append(environment)
        output = Path(environment["REVIEW_OUTPUT_DIR"])
        if environment["REVIEW_EVAL_TITLE"] == "Given title" and environment["PI_MODEL"].endswith("flaky"):
            return subprocess.CompletedProcess([], 1, "", "::error::Pi review failed: stopReason=error\n")
        eval_review.write_json(output / "review.json", {"commit_id": environment["HEAD_SHA"], "event": "COMMENT",
                                                        "body": "ok", "comments": []})
        template_sha = self.template_sha or hashlib.sha256((ACTION_DIR / "prompt.md").read_bytes()).hexdigest()
        eval_review.write_json(output / "meta.json", {"prompt_sha256": "1" * 64, "review_rules_sha256": None,
                                                      "review_rules_source": "none",
                                                      "prompt_template_sha256": template_sha})
        eval_review.write_json(output / "usage.json", {"totalTokens": 42})
        return subprocess.CompletedProcess([], 0, "", "")

    def run_cli(self, *extra):
        args = eval_review.parser().parse_args([
            "run", "--dataset", str(self.dataset), "--repo", str(self.repo), "--image", "pi:test",
            "--out", str(self.root / "out"), "--runs", "2", *extra])
        with redirect_stdout(io.StringIO()) as output:
            status = eval_review.command_run(args, launcher=self.launcher)
        return status, output.getvalue()

    def test_multiple_models_and_thinking_levels_get_separate_run_directories(self):
        with patch.dict(os.environ, {"GH_TOKEN": "gh-secret", "LINEAR_API_KEY": "linear-secret"}):
            status, output = self.run_cli("--model", "openrouter/vendor/a", "--model", "openrouter/vendor/flaky",
                                          "--thinking", "low", "--thinking", "high", "--no-review-md")
        self.assertEqual(status, 0)
        self.assertIn("Nothing is posted to GitHub", output)
        slugs = sorted(path.name for path in (self.root / "out").iterdir())
        self.assertEqual(slugs, ["vendor_a@high", "vendor_a@low", "vendor_flaky@high", "vendor_flaky@low"])
        self.assertEqual(len(self.calls), 16)
        for environment in self.calls:
            self.assertEqual(environment["REVIEW_EVAL_MODE"], "1")
            self.assertEqual(environment["REVIEW_RULES_PATH"], "")
            self.assertNotIn("GH_TOKEN", environment)
            self.assertNotIn("LINEAR_API_KEY", environment)
            self.assertEqual(environment["REVIEW_BASE_SHA"], self.base)
        titles = {environment["REVIEW_EVAL_TITLE"] for environment in self.calls}
        self.assertEqual(titles, {"Change x", "Given title"})
        manifest = json.loads((self.root / "out" / "vendor_flaky@low" / "run.json").read_text())
        self.assertEqual((manifest["model"], manifest["thinking"], manifest["runs"]), ("openrouter/vendor/flaky", "low", 2))
        self.assertEqual((manifest["completed_reviews"], manifest["failed_reviews"]), (2, 2))
        self.assertEqual(manifest["review_md"], {"mode": "none"})
        record = json.loads((self.root / "out" / "vendor_a@low" / "cases" / "pr-7" / "run-1" / "record.json").read_text())
        self.assertEqual((record["status"], record["usage"]["totalTokens"]), ("ok", 42))
        self.assertIn("duration_s", record)
        failed = json.loads((self.root / "out" / "vendor_flaky@low" / "cases" / "pr-8" / "run-1" / "record.json").read_text())
        self.assertEqual(failed["status"], "failed")
        self.assertIn("stopReason=error", failed["error"])

    def test_an_existing_run_is_never_reused(self):
        self.run_cli("--model", "openrouter/vendor/flaky")
        self.calls.clear()
        with self.assertRaisesRegex(eval_review.EvalError, "already holds a run"):
            self.run_cli("--model", "openrouter/vendor/flaky")
        self.assertEqual(self.calls, [])

    def test_candidate_review_md_is_snapshotted_once_and_recorded(self):
        candidate = self.root / "REVIEW.candidate.md"
        candidate.write_text("Flag unbounded retries.\n")
        original = self.launcher

        def editing_launcher(environment, repo):
            candidate.write_text("Edited mid-run.\n")
            return original(environment, repo)

        self.launcher = editing_launcher
        self.run_cli("--model", "openrouter/vendor/a", "--review-md", str(candidate))
        files = {environment["REVIEW_RULES_FILE"] for environment in self.calls}
        self.assertEqual(len(files), 1)
        snapshot = Path(files.pop())
        self.assertNotEqual(snapshot, candidate.resolve())
        self.assertEqual(snapshot.read_text(), "Flag unbounded retries.\n")
        manifest = json.loads((self.root / "out" / "vendor_a@high" / "run.json").read_text())
        self.assertEqual(manifest["review_md"], {
            "mode": "file", "sha256": hashlib.sha256(b"Flag unbounded retries.\n").hexdigest()})

    def test_blank_rules_path_disables_review_rules(self):
        self.run_cli("--model", "openrouter/vendor/a", "--review-rules-path", "")
        self.assertTrue(all(environment["REVIEW_RULES_PATH"] == "" for environment in self.calls))
        manifest = json.loads((self.root / "out" / "vendor_a@high" / "run.json").read_text())
        self.assertEqual(manifest["review_md"], {"mode": "none"})

    def test_review_with_a_changed_prompt_template_counts_as_failed(self):
        self.template_sha = "f" * 64
        status, _ = self.run_cli("--model", "openrouter/vendor/a")
        self.assertEqual(status, 1)
        record = json.loads((self.root / "out" / "vendor_a@high" / "cases" / "pr-7" / "run-1" / "record.json").read_text())
        self.assertEqual(record["status"], "failed")
        self.assertIn("prompt template changed", record["error"])

    def test_relative_paths_resolve_before_the_launcher_runs_elsewhere(self):
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        candidate = elsewhere / "candidate.md"
        candidate.write_text("Rule\n")
        (elsewhere / "cases.json").write_text(self.dataset.read_text())
        previous = os.getcwd()
        os.chdir(elsewhere)
        self.addCleanup(os.chdir, previous)
        args = eval_review.parser().parse_args([
            "run", "--dataset", "cases.json", "--repo", str(self.repo), "--image", "pi:test",
            "--out", "runs/rel", "--runs", "1", "--model", "openrouter/vendor/a", "--review-md", "candidate.md"])
        with redirect_stdout(io.StringIO()):
            self.assertEqual(eval_review.command_run(args, launcher=self.launcher), 0)
        for environment in self.calls:
            self.assertTrue(Path(environment["REVIEW_OUTPUT_DIR"]).is_absolute())
            self.assertTrue(Path(environment["REVIEW_RULES_FILE"]).is_absolute())
            self.assertTrue(str(environment["REVIEW_OUTPUT_DIR"]).startswith(str(elsewhere.resolve() / "runs" / "rel")))
        manifest = json.loads((elsewhere / "runs" / "rel" / "vendor_a@high" / "run.json").read_text())
        self.assertEqual(manifest["dataset"]["path"], str((elsewhere / "cases.json").resolve()))

    def test_missing_commits_and_bad_models_fail_before_any_review(self):
        data = json.loads(self.dataset.read_text())
        data["cases"][0]["head_sha"] = "c" * 40
        self.dataset.write_text(json.dumps(data))
        with self.assertRaisesRegex(eval_review.EvalError, "missing from the local clone"):
            self.run_cli("--model", "openrouter/vendor/a")
        with self.assertRaisesRegex(eval_review.EvalError, "openrouter/model"):
            self.run_cli("--model", "vendor/a")
        self.assertEqual(self.calls, [])

    def test_default_image_is_built_with_the_action_input_defaults(self):
        action = self.root / "action"
        action.mkdir()
        (action / "prompt.md").write_text("Template\n")
        (action / "action.yml").write_text(
            'name: "Fixture"\ninputs:\n  pi_version:\n    description: "Pi"\n    default: "9.8.7"\n'
            '  node_version:\n    required: false\n    default: "31"\nruns:\n  using: "composite"\n')
        self.template_sha = hashlib.sha256(b"Template\n").hexdigest()
        built = []
        launcher = self.launcher
        with patch.object(eval_review, "ACTION_DIR", action), \
                patch.object(eval_review, "run_review_sh", launcher), \
                patch.object(eval_review, "build_image", lambda *build: built.append(build)), \
                patch.dict(os.environ, {"OPENROUTER_API_KEY": "key"}):
            args = eval_review.parser().parse_args([
                "run", "--dataset", str(self.dataset), "--repo", str(self.repo), "--out", str(self.root / "out"),
                "--runs", "1", "--model", "openrouter/vendor/a"])
            with redirect_stdout(io.StringIO()):
                self.assertEqual(eval_review.command_run(args, launcher=launcher), 0)
        self.assertEqual(built, [("pi-code-review:eval", "9.8.7", "31")])
        self.assertTrue(all(environment["PI_REVIEW_IMAGE"] == "pi-code-review:eval" for environment in self.calls))


class UsageTests(unittest.TestCase):
    def test_usage_sums_assistant_turns_from_the_final_event(self):
        usage = {"input": 100, "output": 20, "cacheRead": 5, "cacheWrite": 0, "totalTokens": 125,
                 "cost": {"total": 0.25}}
        events = [
            json.dumps({"type": "agent_end", "messages": [{"role": "assistant", "usage": usage}]}),
            "not json",
            json.dumps({"type": "agent_end", "messages": [
                {"role": "user", "usage": usage},
                {"role": "assistant", "usage": usage, "content": [{"type": "text", "text": "secret"}]},
                {"role": "assistant", "usage": dict(usage, totalTokens="bad")},
            ]}),
        ]
        summary = extract_result.usage(events)
        self.assertEqual(summary["totalTokens"], 125)
        self.assertEqual(summary["input"], 200)
        self.assertEqual(summary["assistantTurns"], 2)
        self.assertAlmostEqual(summary["cost"], 0.5)
        self.assertNotIn("secret", json.dumps(summary))
        self.assertEqual(extract_result.usage([]), {})


CLAUDE_CASES = """\
# Saved by the eval builder
cases:
  - name: pr-4812
    base: 1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a
    head: 2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b
    expected_findings:
      - file: src/refunds/retry.py
        line: 88
        severity: important
        summary: >
          A refund can post twice, because the retry
          sends a new idempotency key.
        failure_scenario: >
          The provider answers late, and a $50 refund is paid twice.
    source: "INC-1042, fixed in PR 4890"
  - name: sha-3333333
    base: 3c3c3c3c3c3c3c3c3c3c3c3c3c3c3c3c3c3c3c3c
    head: 4d4d4d4d4d4d4d4d4d4d4d4d4d4d4d4d4d4d4d4d
    expected_findings: []
    split: test
"""


class ImportTests(unittest.TestCase):
    def test_case_without_expected_findings_is_rejected(self):
        data = eval_review.parse_yaml_subset(CLAUDE_CASES)
        del data["cases"][1]["expected_findings"]
        with self.assertRaisesRegex(eval_review.EvalError, "expected_findings"):
            eval_review.convert_claude_cases(data)

    def test_yaml_subset_parses_eval_cases(self):
        data = eval_review.parse_yaml_subset(CLAUDE_CASES)
        first = data["cases"][0]
        self.assertEqual(first["expected_findings"][0]["line"], 88)
        self.assertEqual(first["expected_findings"][0]["summary"],
                         "A refund can post twice, because the retry sends a new idempotency key.\n")
        self.assertEqual(first["source"], "INC-1042, fixed in PR 4890")
        self.assertEqual(data["cases"][1]["expected_findings"], [])
        self.assertEqual(eval_review.parse_yaml_subset("a:\n  b: |-\n    one\n    two\nc: [x, 'y']\n"),
                         {"a": {"b": "one\ntwo"}, "c": ["x", "y"]})

    def test_claude_cases_convert_to_a_valid_dataset(self):
        dataset = eval_review.convert_claude_cases(eval_review.parse_yaml_subset(CLAUDE_CASES))
        first, second = dataset["cases"]
        self.assertEqual((first["id"], first["pr_number"], first["split"]), ("pr-4812", 4812, "train"))
        self.assertEqual(first["expected_findings"][0]["id"], "pr-4812-1")
        self.assertEqual(first["expected_findings"][0]["path"], "src/refunds/retry.py")
        self.assertIn("Example: The provider answers late", first["expected_findings"][0]["description"])
        self.assertEqual((second["id"], second["split"], second["expected_findings"]), ("sha-3333333", "holdout", []))
        self.assertNotIn("pr_number", second)

    def test_import_command_reads_eval_dir_and_writes_template(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "cases.yaml").write_text(CLAUDE_CASES)
            out = root / "dataset.json"
            with redirect_stdout(io.StringIO()), patch("sys.stderr", io.StringIO()):
                self.assertEqual(eval_review.main(["import-claude", "--eval-dir", str(root), "--out", str(out)]), 0)
            self.assertEqual(len(eval_review.load_dataset(out)[0]), 2)
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(eval_review.main(["import-claude", "--template"]), 0)
            self.assertEqual(len(eval_review.parse_dataset(json.loads(output.getvalue()))), 2)
            with patch("sys.stderr", io.StringIO()) as error:
                self.assertEqual(eval_review.main(["import-claude", "--eval-dir", str(root / "missing")]), 1)
            self.assertIn("--template", error.getvalue())


if __name__ == "__main__":
    unittest.main()

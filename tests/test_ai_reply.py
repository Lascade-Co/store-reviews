import json
import os
import subprocess
import unittest
from unittest.mock import Mock, patch

from common import ai_reply
from common.ai_reply import MAX_SUGGESTED_REPLY_LENGTH, generate_suggested_replies


REVIEWS = [
    {
        "id": "r1",
        "platform": "Google Play",
        "rating": 5,
        "title": "",
        "body": "buena",
        "examples": [{"review": "great app", "reply": "Thanks so much!"}],
    },
    {"id": "r2", "platform": "Apple App Store", "rating": 2, "title": "Bad", "body": "too costly"},
]


class GenerateSuggestedRepliesTests(unittest.TestCase):
    def test_empty_input_returns_empty_without_codex(self):
        with patch.object(ai_reply, "_codex_available", return_value=True) as avail:
            self.assertEqual(generate_suggested_replies([]), {})
            avail.assert_not_called()

    def test_missing_codex_auth_skips(self):
        with patch.object(ai_reply, "_codex_available", return_value=False):
            with patch("common.ai_reply.subprocess.run") as run:
                self.assertEqual(generate_suggested_replies(REVIEWS), {})
                run.assert_not_called()

    def test_reads_codex_output_file_as_id_to_string(self):
        def fake_run(cmd, **kwargs):
            # The retrieved examples must be handed to Codex in the prompt.
            self.assertIn('"examples"', kwargs["input"])
            with open(os.path.join(kwargs["cwd"], "suggested_replies.json"), "w", encoding="utf-8") as fh:
                json.dump({"r1": "¡Gracias!", "r2": "Contact the provider."}, fh)

            class R:  # minimal CompletedProcess stand-in
                pass

            return R()

        with patch.object(ai_reply, "_codex_available", return_value=True), \
             patch("common.ai_reply.subprocess.run", side_effect=fake_run) as run:
            result = generate_suggested_replies(REVIEWS)

        self.assertEqual(result, {"r1": "¡Gracias!", "r2": "Contact the provider."})
        # Correct codex invocation.
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[:2], ["codex", "exec"])
        self.assertIn("--sandbox", cmd)

    def _capture_prompt(self, env):
        captured = {}

        def fake_run(cmd, **kwargs):
            captured["prompt"] = kwargs["input"]
            with open(os.path.join(kwargs["cwd"], "suggested_replies.json"), "w", encoding="utf-8") as fh:
                json.dump({"r1": "ok", "r2": "ok"}, fh)

            class R:
                pass

            return R()

        with patch.object(ai_reply, "_codex_available", return_value=True), patch.dict(
            os.environ, env
        ), patch("common.ai_reply.subprocess.run", side_effect=fake_run):
            generate_suggested_replies(REVIEWS)
        return captured["prompt"]

    def test_app_description_included_when_app_features_set(self):
        prompt = self._capture_prompt({"APP_FEATURES": "Compares flight prices across many airlines.", "APP_NAME": ""})
        self.assertIn("ABOUT THIS APP", prompt)
        self.assertIn("Compares flight prices across many airlines.", prompt)
        self.assertIn("aggregator", prompt.lower())  # company context is present too

    def test_app_name_is_in_the_prompt_and_rules_forbid_other_names(self):
        prompt = self._capture_prompt({"APP_NAME": "Flights70", "APP_FEATURES": ""})
        self.assertIn("ABOUT THIS APP", prompt)
        self.assertIn('"Flights70"', prompt)  # the app's own name is stated
        # The rule telling the model not to carry over an example's app name.
        self.assertIn("carry an app or brand name over from an example", prompt)

    def test_app_description_omitted_when_app_name_and_features_empty(self):
        prompt = self._capture_prompt({"APP_FEATURES": "", "APP_NAME": ""})
        # The section header appears in a rule now, so check the identity CONTENT
        # (the name line) is absent rather than the bare "ABOUT THIS APP" string.
        self.assertNotIn("This app's name is", prompt)
        self.assertIn("aggregator", prompt.lower())  # company context still present

    def test_dict_wrapped_reply_is_tolerated(self):
        def fake_run(cmd, **kwargs):
            with open(os.path.join(kwargs["cwd"], "suggested_replies.json"), "w", encoding="utf-8") as fh:
                json.dump({"r1": {"reply": "Thanks!"}}, fh)  # model wrapped it in an object
            return None

        with patch.object(ai_reply, "_codex_available", return_value=True), \
             patch("common.ai_reply.subprocess.run", side_effect=fake_run):
            result = generate_suggested_replies(REVIEWS)

        self.assertEqual(result["r1"], "Thanks!")

    def test_codex_failure_returns_empty(self):
        with patch.object(ai_reply, "_codex_available", return_value=True), \
             patch("common.ai_reply.subprocess.run", side_effect=RuntimeError("codex died")):
            self.assertEqual(generate_suggested_replies(REVIEWS), {})

    def test_codex_nonzero_exit_logs_stderr_not_prompt(self):
        error = subprocess.CalledProcessError(
            returncode=1,
            cmd=["codex", "exec"],
            output="You write official public developer replies ...",  # prompt echo
            stderr="ERROR codex_login::auth::manager: token_revoked",
        )
        with patch.object(ai_reply, "_codex_available", return_value=True), \
             patch("common.ai_reply.subprocess.run", side_effect=error):
            with self.assertLogs("common.ai_reply", level="WARNING") as logs:
                self.assertEqual(generate_suggested_replies(REVIEWS), {})
        logged = "\n".join(logs.output)
        # The real cause (stderr) is surfaced; the prompt echo on stdout is not.
        self.assertIn("token_revoked", logged)
        self.assertNotIn("official public developer replies", logged)

    def test_codex_stderr_is_deduplicated(self):
        # Same message repeated with different timestamps -> collapsed to one (xN).
        stderr = "\n".join(
            f"2026-10-06T23:57:3{i}.000000Z ERROR auth::manager: refresh token was revoked"
            for i in range(5)
        )
        error = subprocess.CalledProcessError(returncode=1, cmd=["codex"], output="", stderr=stderr)
        with patch.object(ai_reply, "_codex_available", return_value=True), \
             patch("common.ai_reply.subprocess.run", side_effect=error):
            with self.assertLogs("common.ai_reply", level="WARNING") as logs:
                self.assertEqual(generate_suggested_replies(REVIEWS), {})
        logged = "\n".join(logs.output)
        self.assertIn("(x5) ERROR auth::manager: refresh token was revoked", logged)
        # The message appears once (as the deduped line), not five times.
        self.assertEqual(logged.count("refresh token was revoked"), 1)

    def test_codex_timeout_logs_captured_stderr(self):
        timeout = subprocess.TimeoutExpired(
            cmd=["codex", "exec"], timeout=600, output="", stderr="hung waiting on model"
        )
        with patch.object(ai_reply, "_codex_available", return_value=True), \
             patch("common.ai_reply.subprocess.run", side_effect=timeout):
            with self.assertLogs("common.ai_reply", level="WARNING") as logs:
                self.assertEqual(generate_suggested_replies(REVIEWS), {})
        self.assertIn("hung waiting on model", "\n".join(logs.output))

    def test_missing_output_file_returns_empty(self):
        with patch.object(ai_reply, "_codex_available", return_value=True), \
             patch("common.ai_reply.subprocess.run", return_value=None):
            # subprocess "succeeded" but wrote no file -> open() raises -> {}
            self.assertEqual(generate_suggested_replies(REVIEWS), {})

    def test_overlong_and_blank_replies_are_clamped_and_dropped(self):
        def fake_run(cmd, **kwargs):
            with open(os.path.join(kwargs["cwd"], "suggested_replies.json"), "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "r1": "x" * 600,  # overlong
                        "r2": "   ",  # blank
                        "r3": 5,  # non-string, non-dict
                        "r4": {"not_reply": "x"},  # dict without a reply
                    },
                    fh,
                )
            return None

        with patch.object(ai_reply, "_codex_available", return_value=True), \
             patch("common.ai_reply.subprocess.run", side_effect=fake_run):
            result = generate_suggested_replies(REVIEWS)

        self.assertEqual(len(result["r1"]), MAX_SUGGESTED_REPLY_LENGTH)
        self.assertNotIn("r2", result)  # blank reply dropped
        self.assertNotIn("r3", result)  # non-string dropped
        self.assertNotIn("r4", result)  # dict without reply dropped


class RegenerationFeedbackTests(unittest.TestCase):
    def test_feedback_adds_previous_reply_and_problems_to_the_prompt(self):
        captured = {}

        def fake_run(cmd, **kwargs):
            captured["input"] = kwargs["input"]
            with open(os.path.join(kwargs["cwd"], "suggested_replies.json"), "w", encoding="utf-8") as fh:
                json.dump({"r1": "Better reply."}, fh)
            return None

        items = [{"id": "r1", "platform": "Google Play", "rating": 5, "title": "", "body": "great",
                  "examples": [], "reply": "Old reply."}]
        with patch.object(ai_reply, "_codex_available", return_value=True), \
             patch("common.ai_reply.subprocess.run", side_effect=fake_run):
            result = generate_suggested_replies(items, feedback={"r1": "too generic"})
        self.assertEqual(result, {"r1": "Better reply."})
        self.assertIn("too generic", captured["input"])  # critique fed back
        self.assertIn("Old reply.", captured["input"])  # previous reply fed back


class JudgeRepliesTests(unittest.TestCase):
    ITEMS = [
        {"id": "r1", "platform": "Google Play", "rating": 5, "title": "", "body": "great", "reply": "Thanks!"},
        {"id": "r2", "platform": "Apple App Store", "rating": 1, "title": "", "body": "charged twice",
         "reply": "We will refund you $20 next week."},
    ]

    def test_empty_items_returns_empty(self):
        self.assertEqual(ai_reply.judge_replies([]), {})

    def test_parses_and_normalizes_verdicts(self):
        data = {
            "r1": {"verdict": "pass", "violations": []},
            "r2": {"verdict": "FAIL", "violations": ["promises a refund", "invents an amount"]},
            "r3": "not a dict",  # ignored
        }
        with patch.object(ai_reply, "_run_codex_json", return_value=data):
            verdicts = ai_reply.judge_replies(self.ITEMS)
        self.assertTrue(verdicts["r1"]["ok"])
        self.assertFalse(verdicts["r2"]["ok"])
        self.assertEqual(verdicts["r2"]["violations"], ["promises a refund", "invents an amount"])
        self.assertNotIn("r3", verdicts)

    def test_codex_failure_returns_empty_so_nothing_is_approved(self):
        with patch.object(ai_reply, "_run_codex_json", return_value=None):
            self.assertEqual(ai_reply.judge_replies(self.ITEMS), {})

    def test_judge_reads_its_own_output_file_and_passes_the_reply(self):
        def fake_run(cmd, **kwargs):
            self.assertIn('"reply"', kwargs["input"])  # the candidate reply is handed to Codex
            with open(os.path.join(kwargs["cwd"], "reply_review.json"), "w", encoding="utf-8") as fh:
                json.dump({"r1": {"verdict": "PASS", "violations": []}}, fh)
            return None

        with patch.object(ai_reply, "_codex_available", return_value=True), \
             patch("common.ai_reply.subprocess.run", side_effect=fake_run):
            verdicts = ai_reply.judge_replies(self.ITEMS)
        self.assertTrue(verdicts["r1"]["ok"])


class ReplyPayloadTests(unittest.TestCase):
    REVIEW = {"id": "r1", "platform": "X", "rating": 5, "title": "", "body": "b",
              "examples": [], "reply": "old reply"}

    def test_no_feedback_omits_revision_fields(self):
        item = ai_reply._reply_payload(self.REVIEW, None)
        self.assertNotIn("previous_reply", item)
        self.assertNotIn("problems", item)

    def test_feedback_adds_previous_reply_and_problems(self):
        item = ai_reply._reply_payload(self.REVIEW, {"r1": "too generic"})
        self.assertEqual(item["previous_reply"], "old reply")
        self.assertEqual(item["problems"], "too generic")


class SafeToAutosendTests(unittest.TestCase):
    def test_flags_money_promises_and_dates(self):
        for unsafe in [
            "We will refund you.",
            "You'll get $20 back.",
            "A fix is coming next week.",
            "We guarantee a resolution.",
            "We will add this feature.",
        ]:
            self.assertFalse(ai_reply.reply_is_safe_to_autosend(unsafe), unsafe)

    def test_flags_money_signals_in_any_language(self):
        # The deterministic backstop catches language-AGNOSTIC money (currency
        # symbols / amounts) regardless of the reply's language. (Semantic
        # refund-words with no amount are the multilingual judge's job, not this
        # regex's — a keyword list can't cover every language.)
        for unsafe in [
            "Le devolveremos 50€ pronto.",            # es + € symbol
            "We'll send ¥5000 back.",                 # ¥ symbol
            "払い戻し ₹500 完了。",                     # ₹ symbol (non-Latin script)
            "Vous recevrez 20 EUR.",                  # amount-first code
            "You will receive USD 50 as goodwill.",   # code-first
            "Le devolveremos Rs 500.",                # rupees, code-first
        ]:
            self.assertFalse(ai_reply.reply_is_safe_to_autosend(unsafe), unsafe)

    def test_currency_code_substrings_are_not_held(self):
        # Token boundaries keep currency codes from matching inside ordinary words.
        for safe in [
            "Thanks, we fixed 2 audio glitches.",   # 'aud' inside 'audio'
            "We resolved 3 cadence issues.",         # 'cad' inside 'cadence'
        ]:
            self.assertTrue(ai_reply.reply_is_safe_to_autosend(safe), safe)

    def test_allows_a_normal_reply(self):
        self.assertTrue(
            ai_reply.reply_is_safe_to_autosend(
                "Thanks for the feedback! Please contact the provider from your booking email."
            )
        )

    def test_allows_a_normal_non_english_reply(self):
        self.assertTrue(
            ai_reply.reply_is_safe_to_autosend(
                "¡Gracias por tu reseña! Nos alegra que la app te resulte clara y útil."
            )
        )


class VetForAutosendTests(unittest.TestCase):
    def _items(self, reply):
        return [{"id": "r1", "platform": "Google Play", "rating": 5, "title": "",
                 "body": "great", "examples": [], "reply": reply}]

    def test_pass_first_try_is_approved_without_regenerating(self):
        with patch.object(ai_reply, "judge_replies", return_value={"r1": {"ok": True, "violations": []}}) as judge, \
             patch.object(ai_reply, "generate_suggested_replies") as regen:
            results = ai_reply.vet_for_autosend(self._items("Thanks!"))
        self.assertEqual(ai_reply.approved_replies(results), {"r1": "Thanks!"})
        self.assertEqual(results["r1"]["attempts"], 1)
        self.assertTrue(results["r1"]["approved"])
        judge.assert_called_once()
        regen.assert_not_called()

    def test_fail_then_regenerate_with_critique_then_pass(self):
        judge = Mock(side_effect=[
            {"r1": {"ok": False, "violations": ["too generic"]}},
            {"r1": {"ok": True, "violations": []}},
        ])
        with patch.object(ai_reply, "judge_replies", judge), \
             patch.object(ai_reply, "generate_suggested_replies",
                          return_value={"r1": "Specific, better reply."}) as regen:
            results = ai_reply.vet_for_autosend(self._items("Generic."), max_attempts=3)
        self.assertEqual(ai_reply.approved_replies(results), {"r1": "Specific, better reply."})
        self.assertEqual(results["r1"]["attempts"], 2)  # approved on the 2nd round
        self.assertEqual(judge.call_count, 2)
        regen.assert_called_once()
        self.assertIn("r1", regen.call_args.kwargs["feedback"])  # critique was fed back

    def test_still_failing_after_cap_is_held(self):
        with patch.object(ai_reply, "judge_replies", return_value={"r1": {"ok": False, "violations": ["bad"]}}), \
             patch.object(ai_reply, "generate_suggested_replies", return_value={"r1": "still bad"}):
            results = ai_reply.vet_for_autosend(self._items("bad"), max_attempts=2)
        self.assertEqual(ai_reply.approved_replies(results), {})
        self.assertFalse(results["r1"]["approved"])
        self.assertEqual(results["r1"]["attempts"], 2)
        self.assertIn("did not approve", results["r1"]["reason"])

    def test_judge_outage_approves_nothing(self):
        with patch.object(ai_reply, "judge_replies", return_value={}), \
             patch.object(ai_reply, "generate_suggested_replies") as regen:
            results = ai_reply.vet_for_autosend(self._items("Thanks!"))
            regen.assert_not_called()
        self.assertEqual(ai_reply.approved_replies(results), {})
        self.assertIn("unavailable", results["r1"]["reason"])

    def test_judge_pass_but_unsafe_keyword_is_held(self):
        with patch.object(ai_reply, "judge_replies", return_value={"r1": {"ok": True, "violations": []}}), \
             patch.object(ai_reply, "generate_suggested_replies") as regen:
            results = ai_reply.vet_for_autosend(self._items("We will refund you."))
            regen.assert_not_called()
        self.assertEqual(ai_reply.approved_replies(results), {})
        self.assertIn("safety", results["r1"]["reason"])


class ModelSelectionTests(unittest.TestCase):
    """The -m model and -c model_reasoning_effort flags are built from env/defaults."""

    def _capture_cmd(self, call, output_file, payload):
        captured = {}

        def fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            with open(os.path.join(kwargs["cwd"], output_file), "w", encoding="utf-8") as fh:
                json.dump(payload, fh)
            return None

        with patch.object(ai_reply, "_codex_available", return_value=True), \
             patch("common.ai_reply.subprocess.run", side_effect=fake_run):
            call()
        return captured["cmd"]

    def test_generation_passes_model_and_effort_from_env(self):
        with patch.dict(os.environ, {"CODEX_MODEL": "gpt-6.2-sol", "CODEX_REASONING_EFFORT": "medium"}):
            cmd = self._capture_cmd(
                lambda: generate_suggested_replies(REVIEWS), "suggested_replies.json", {"r1": "ok"}
            )
        self.assertEqual(cmd[cmd.index("-m") + 1], "gpt-6.2-sol")
        self.assertTrue(any('model_reasoning_effort="medium"' in a for a in cmd))
        self.assertEqual(cmd[-1], "-")  # prompt-from-stdin marker stays last

    def test_judge_uses_its_own_model_and_effort_from_env(self):
        item = [{"id": "r1", "platform": "X", "rating": 5, "title": "", "body": "b", "reply": "hi"}]
        with patch.dict(os.environ, {"CODEX_JUDGE_MODEL": "gpt-6.2-astra", "CODEX_JUDGE_EFFORT": "high"}):
            cmd = self._capture_cmd(
                lambda: ai_reply.judge_replies(item), "reply_review.json",
                {"r1": {"verdict": "PASS", "violations": []}},
            )
        self.assertEqual(cmd[cmd.index("-m") + 1], "gpt-6.2-astra")
        self.assertTrue(any('model_reasoning_effort="high"' in a for a in cmd))

    def test_defaults_apply_when_env_unset(self):
        with patch.dict(os.environ):  # snapshot + auto-restore
            os.environ.pop("CODEX_MODEL", None)
            os.environ.pop("CODEX_REASONING_EFFORT", None)
            cmd = self._capture_cmd(
                lambda: generate_suggested_replies(REVIEWS), "suggested_replies.json", {"r1": "ok"}
            )
        self.assertEqual(cmd[cmd.index("-m") + 1], ai_reply.DEFAULT_GEN_MODEL)
        self.assertTrue(any(f'model_reasoning_effort="{ai_reply.DEFAULT_GEN_EFFORT}"' in a for a in cmd))


class FailureReasonTests(unittest.TestCase):
    """The raw cause carried to the dashboard when no reply is drafted."""

    def test_captures_codex_exit_cause_and_clears_on_success(self):
        err = subprocess.CalledProcessError(1, "codex", stderr="model_not_supported")
        with patch("common.ai_reply._codex_available", return_value=True), \
             patch("subprocess.run", side_effect=err):
            self.assertIsNone(ai_reply._run_codex_json("p", "o.json", purpose="t"))
        self.assertIn("model_not_supported", ai_reply.last_codex_error())  # raw cause kept

        with patch("common.ai_reply._codex_available", return_value=True), \
             patch("subprocess.run"), \
             patch("builtins.open", unittest.mock.mock_open(read_data='{"r1": "hi"}')):
            self.assertEqual(ai_reply._run_codex_json("p", "o.json", purpose="t"), {"r1": "hi"})
        self.assertEqual(ai_reply.last_codex_error(), "")  # a clean run clears it

    def test_failure_reasons_only_covers_ids_without_a_reply(self):
        ai_reply._LAST_CODEX_ERROR = "boom"
        reasons = ai_reply.failure_reasons(["a", "b", "c"], {"b": "drafted"})
        self.assertEqual(set(reasons), {"a", "c"})  # b got a reply → no reason
        self.assertEqual(reasons["a"], "boom")  # the raw cause, verbatim


if __name__ == "__main__":
    unittest.main()

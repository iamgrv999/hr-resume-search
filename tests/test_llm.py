"""The AI client: Gemini as main provider, Ollama as fallback, schema limits, contact details hidden."""

import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from backend import config, llm, profile_extraction


SCHEMA = {
    "type": "object",
    "properties": {
        "name": {"type": "string", "maxLength": 5},
        "skills": {"type": "array", "maxItems": 2, "items": {"type": "string", "maxLength": 3}},
        "function": {"type": "string", "enum": ["HR", "Other"]},
    },
    "required": ["name", "skills", "function"],
}


class FakeModels:
    def __init__(self, answers):
        self.answers = list(answers)
        self.calls = []

    def generate_content(self, model, contents, config):
        self.calls.append({"model": model, "contents": contents, "config": config})
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return SimpleNamespace(text=answer, candidates=[],
                               usage_metadata=SimpleNamespace(prompt_token_count=10, candidates_token_count=5))


def settings(**values):
    defaults = {"LLM_PROVIDER": "gemini", "LLM_FALLBACK": "", "GEMINI_API_KEY": "test-key",
                "GEMINI_MODEL": "gemini-3.5-flash-lite", "GEMINI_THINKING_LEVEL": "minimal", "LLM_MASK_PERSONAL": True}
    defaults.update(values)
    return patch.multiple(config, **defaults)


class LLMTests(unittest.TestCase):
    def setUp(self):
        llm._availability.clear()
        llm._gemini_client.cache_clear()
        self.addCleanup(llm._availability.clear)
        self.addCleanup(llm._gemini_client.cache_clear)

    def test_schema_limits_are_enforced_on_the_answer(self):
        data = llm.enforce_schema(SCHEMA, {"name": "Priyanka", "skills": ["Excel", "SAP", "Tally"], "function": "HR"})
        self.assertEqual({"name": "Priya", "skills": ["Exc", "SAP"], "function": "HR"}, data)

    def test_gemini_schema_drops_limits_but_keeps_enum(self):
        # Gemini answered 400 "too many states" on the live server (5 Dec 2026) while maxItems was sent.
        cleaned = llm._gemini_schema(SCHEMA)
        self.assertNotIn("maxLength", json.dumps(cleaned))
        self.assertNotIn("maxItems", json.dumps(cleaned))
        self.assertEqual(["HR", "Other"], cleaned["properties"]["function"]["enum"])
        self.assertNotIn("enum", json.dumps(llm._gemini_schema(SCHEMA, drop_enums=True)))
        self.assertIn("maxLength", SCHEMA["properties"]["name"])  # the caller's schema is not changed
        self.assertEqual(2, SCHEMA["properties"]["skills"]["maxItems"])

    def test_cv_schema_sent_to_gemini_has_no_limits(self):
        sent = json.dumps(llm._gemini_schema(profile_extraction.extraction_schema()))
        for keyword in ("maxItems", "maxLength", "minimum", "maximum"):
            self.assertNotIn(keyword, sent)

    def test_too_complex_schema_is_retried_without_enums(self):
        from google.genai import errors

        too_big = errors.ClientError(400, {"error": {"code": 400, "message": "The specified schema produces a "
                                                     "constraint that has too many states for serving."}})
        fake = FakeModels([too_big, '{"name": "Ok", "skills": ["A", "B", "C"], "function": "HR"}'])
        with settings(), patch.object(llm, "_gemini_client", lambda timeout: SimpleNamespace(models=fake)):
            data = llm.generate_json("s", "p", SCHEMA)
            self.assertTrue(llm.is_available())
        self.assertEqual(["A", "B"], data["skills"])  # limits still applied after parsing
        self.assertIn("enum", json.dumps(fake.calls[0]["config"].response_json_schema))
        self.assertNotIn("enum", json.dumps(fake.calls[1]["config"].response_json_schema))

    def test_gemini_call_asks_for_json_with_the_schema(self):
        fake = FakeModels(['{"name": "Priyanka", "skills": ["Excel"], "function": "HR"}'])
        with settings(), patch.object(llm, "_gemini_client", lambda timeout: SimpleNamespace(models=fake)):
            data = llm.generate_json("system text", "prompt text", SCHEMA, max_output_tokens=300)
        self.assertEqual("Priya", data["name"])
        call = fake.calls[0]
        self.assertEqual("gemini-3.5-flash-lite", call["model"])
        self.assertEqual("application/json", call["config"].response_mime_type)
        self.assertEqual("system text", call["config"].system_instruction)
        self.assertEqual(["HR", "Other"], call["config"].response_json_schema["properties"]["function"]["enum"])
        self.assertEqual("MINIMAL", call["config"].thinking_config.thinking_level.value)

    def test_cut_off_json_is_retried_with_more_room(self):
        fake = FakeModels(['{"name": "Pri', '{"name": "Ok", "skills": [], "function": "Other"}'])
        with settings(), patch.object(llm, "_gemini_client", lambda timeout: SimpleNamespace(models=fake)):
            self.assertEqual("Ok", llm.generate_json("s", "p", SCHEMA, max_output_tokens=300)["name"])
        self.assertGreater(fake.calls[1]["config"].max_output_tokens, fake.calls[0]["config"].max_output_tokens)

    def test_bad_key_falls_back_to_ollama_and_is_skipped_for_a_while(self):
        from google.genai import errors

        fake = FakeModels([errors.ClientError(400, {"error": {"message": "API key not valid", "code": 400}})])
        with settings(LLM_FALLBACK="ollama"), \
                patch.object(llm, "_gemini_client", lambda timeout: SimpleNamespace(models=fake)), \
                patch.object(llm, "_ollama_check", lambda: (True, "ready")), \
                patch.object(llm, "_ollama_generate", return_value={"name": "Local", "skills": [], "function": "HR"}):
            self.assertEqual("Local", llm.generate_json("s", "p", SCHEMA)["name"])
            self.assertFalse(llm._provider_status("gemini")["available"])
            self.assertEqual("ollama", llm.status()["provider"])
            self.assertIn("fallback", llm.status()["detail"])
            self.assertTrue(llm.active_model().startswith("ollama:"))

    def test_without_fallback_a_failure_means_rules_only(self):
        fake = FakeModels([ConnectionError("no route to host")])
        with settings(), patch.object(llm, "_gemini_client", lambda timeout: SimpleNamespace(models=fake)):
            with self.assertRaises(llm.LLMUnavailableError):
                llm.generate_json("s", "p", SCHEMA)
            self.assertFalse(llm.is_available())

    def test_missing_key_is_reported(self):
        with settings(GEMINI_API_KEY=""):
            state = llm.status()
        self.assertFalse(state["available"])
        self.assertIn("GEMINI_API_KEY", state["detail"])

    def test_contact_details_are_hidden_before_text_goes_to_gemini(self):
        text = "Priya Menon\nEmail: priya.menon@example.com | Phone: +91 90000 00003\nHR Manager, Mumbai"
        with settings():
            sent = profile_extraction.for_cloud(text)
        self.assertNotIn("priya.menon@example.com", sent)
        self.assertNotIn("90000", sent)
        self.assertIn("Priya Menon", sent)
        with settings(LLM_PROVIDER="ollama", LLM_FALLBACK=""):
            self.assertEqual(text, profile_extraction.for_cloud(text))  # stays on this machine: unchanged
        with settings(LLM_MASK_PERSONAL=False):
            self.assertEqual(text, profile_extraction.for_cloud(text))


if __name__ == "__main__":
    unittest.main()

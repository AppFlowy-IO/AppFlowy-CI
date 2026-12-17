"""Exercise Ollama recovery at the CI request and test-command boundaries."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

import ollama_chat_slot as guard


BASE = "http://ollama.test/proxy"
MODEL = "qwen3.5:4b"
CHAT = BASE + "/v1/chat/completions"
PS = BASE + "/api/ps"
UNLOAD = BASE + "/api/generate"
ANSWER = {"choices": [{"message": {"content": "OK"}}]}
RESIDENT = {"models": [{"name": MODEL}, {"name": "bge-m3:latest"}]}
OTHER_MODEL = {"models": [{"name": "bge-m3:latest"}]}
ACCEPTED = {"done": True, "done_reason": "unload"}


class OllamaChatSlotTests(unittest.TestCase):
    def setUp(self):
        self.slot = guard.ChatSlot(BASE + "/v1/", MODEL)
        self.request = self.enterContext(patch.object(guard, "request"))

    def endpoints(self):
        return [call.args[0] for call in self.request.call_args_list]

    def test_healthy_or_transient_timeout_keeps_the_runner(self):
        self.request.side_effect = [ANSWER, TimeoutError(), ANSWER]
        self.slot.check()
        self.slot.check()
        self.assertEqual(self.endpoints(), [CHAT, CHAT, CHAT])

    def test_timed_out_resident_model_drains_and_must_generate_again(self):
        self.request.side_effect = [
            TimeoutError(), TimeoutError(), RESIDENT, ACCEPTED, RESIDENT, OTHER_MODEL, ANSWER,
        ]
        with patch.object(guard.time, "sleep") as sleep:
            self.slot.check()
        self.assertEqual(self.endpoints(), [CHAT, CHAT, PS, UNLOAD, PS, PS, CHAT])
        self.assertEqual(self.request.call_args_list[3].kwargs["body"],
                         {"model": MODEL, "keep_alive": 0, "stream": False})
        sleep.assert_called_once()

    def test_acknowledged_unload_is_not_repeated_while_chat_is_stuck(self):
        self.request.side_effect = [
            TimeoutError(), TimeoutError(), RESIDENT, ACCEPTED, OTHER_MODEL, TimeoutError(),
            TimeoutError(), TimeoutError(), ANSWER,
        ]
        with self.assertRaises(TimeoutError):
            self.slot.check()
        with self.assertRaisesRegex(RuntimeError, "previous Ollama unload"):
            self.slot.check()
        self.slot.check()
        self.assertEqual(self.endpoints().count(UNLOAD), 1)
        self.assertFalse(self.slot.unload_requested)

    def test_missing_model_or_provider_error_never_triggers_an_unload(self):
        self.request.side_effect = [
            TimeoutError(), TimeoutError(), OTHER_MODEL,
            HTTPError(CHAT, 503, "busy", {}, None),
            {"choices": []},
        ]
        for error in (RuntimeError, HTTPError, ValueError):
            with self.assertRaises(error):
                self.slot.check()
        self.assertNotIn(UNLOAD, self.endpoints())

    def test_a_peer_can_reload_before_the_monitor_observes_an_empty_slot(self):
        self.request.side_effect = [TimeoutError(), TimeoutError(), RESIDENT, ACCEPTED, ANSWER]
        with patch.object(guard, "DRAIN_TIMEOUT", 0):
            self.slot.check()
        self.assertEqual(self.endpoints()[-1], CHAT)

    def test_monitor_runs_during_the_actual_step_and_preserves_its_exit_code(self):
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory, "checked")
            script = Path(directory, "tests.sh")
            script.write_text(f'for i in {{1..200}}; do\n'
                              f'  [[ ! -e "{marker}" ]] || exit 23\n'
                              '  sleep 0.01\ndone\nexit 99\n')
            with (patch.object(guard, "CHECK_INTERVAL", 0.01),
                  patch.object(self.slot, "check_and_report", marker.touch)):
                self.assertEqual(guard.run_tests(self.slot, ["bash", str(script)]), 23)

    def test_embedding_only_lane_runs_without_any_chat_probe_or_monitor(self):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory, "tests.sh")
            script.write_text("exit 23\n")
            result = subprocess.run([sys.executable, "-IB", guard.__file__, str(script)],
                                    env={"PATH": os.environ["PATH"], "AI_ON_OLLAMA": "true",
                                         "OLLAMA_EMBEDDINGS_ONLY": "true"})
            self.assertEqual(result.returncode, 23)

    def test_provider_key_lane_runs_bash_without_ollama_configuration(self):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory, "tests.sh")
            script.write_text("false | true\nexit 99\n")
            result = subprocess.run([sys.executable, "-IB", guard.__file__, str(script)],
                                    env={"PATH": os.environ["PATH"], "AI_ON_OLLAMA": "false"})
            self.assertEqual(result.returncode, 1)


if __name__ == "__main__":
    unittest.main()

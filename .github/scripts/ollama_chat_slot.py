"""Recover CI's resident Ollama chat model when its completion slot stops answering."""

import json
import os
import subprocess
import sys
import threading
import time
from http.client import HTTPException
from urllib.request import Request, urlopen


PROBE_TIMEOUT = 30
CONTROL_TIMEOUT = 5
DRAIN_TIMEOUT = 45
CHECK_INTERVAL = 60


def request(url, *, body=None, timeout):
    data = json.dumps(body).encode() if body is not None else None
    req = Request(url, data=data, headers={"Content-Type": "application/json"})
    with urlopen(req, timeout=timeout) as response:
        return json.load(response)


class ChatSlot:
    def __init__(self, base_url, model):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.unload_requested = False

    def probe(self):
        response = request(self.base_url + "/chat/completions", timeout=PROBE_TIMEOUT, body={
            "model": self.model,
            "messages": [{"role": "user", "content": "Reply with OK."}],
            "max_tokens": 8,
            "reasoning_effort": "none",
            "stream": False,
        })
        match response:
            case {"choices": [{"message": {"content": str(content)}}, *_]} if content.strip():
                self.unload_requested = False
            case _:
                raise ValueError("Ollama returned an empty or invalid chat completion")

    def resident(self, native_url):
        state = request(native_url + "/ps", timeout=CONTROL_TIMEOUT)
        models = state.get("models") if isinstance(state, dict) else None
        if not isinstance(models, list):
            raise ValueError("Ollama returned an invalid resident model list")
        return any(isinstance(model, dict) and model.get("name") == self.model for model in models)

    def check(self):
        for _ in range(2):
            try:
                self.probe()
                return
            except TimeoutError:
                print(f"Ollama chat probe for {self.model} timed out", flush=True)

        if self.unload_requested:
            raise RuntimeError("Waiting for the previous Ollama unload to take effect")
        if not self.base_url.endswith("/v1"):
            raise ValueError("Ollama slot recovery needs the provider's /v1 base URL")
        native_url = self.base_url.removesuffix("/v1") + "/api"
        if not self.resident(native_url):
            raise RuntimeError(f"Waiting for the normal warm-up to load {self.model}")

        # Ollama expires only this model and defers the unload while a client holds a reference.
        # Leave the runner idle while it drains. Another client may reload it between polls.
        print(f"::warning::Requesting an idle unload of Ollama chat model {self.model}", flush=True)
        response = request(native_url + "/generate", timeout=CONTROL_TIMEOUT, body={
            "model": self.model, "keep_alive": 0, "stream": False,
        })
        acknowledged = (isinstance(response, dict) and response.get("done") is True
                        and response.get("done_reason") == "unload")
        if not acknowledged:
            raise RuntimeError("Ollama did not acknowledge the model unload")
        self.unload_requested = True
        deadline = time.monotonic() + DRAIN_TIMEOUT
        while time.monotonic() < deadline and self.resident(native_url):
            time.sleep(2)
        self.probe()
        print(f"Ollama chat model {self.model} answered after recovery", flush=True)

    def check_and_report(self):
        try:
            self.check()
            return True
        except (OSError, HTTPException, ValueError, RuntimeError) as error:
            print(f"::warning::Ollama chat slot check for {self.model}: {error}", flush=True)
            return False


def run_tests(slot, command):
    # A daemon thread lives only as long as this Actions step, including on cancellation.
    finished = threading.Event()

    def monitor():
        while not finished.wait(CHECK_INTERVAL):
            slot.check_and_report()

    threading.Thread(target=monitor, daemon=True).start()
    try:
        status = subprocess.run(command).returncode
    finally:
        finished.set()
    return status if status >= 0 else 128 - status


def main(arguments):
    if len(arguments) > 1:
        sys.exit("Usage: ollama_chat_slot.py [actions-step.sh]")
    command = ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", *arguments]
    if arguments and (os.environ.get("AI_ON_OLLAMA") != "true"
                      or os.environ.get("OLLAMA_EMBEDDINGS_ONLY") == "true"):
        os.execvp(command[0], command)
    slot = ChatSlot(os.environ["CI_OLLAMA_BASE_URL"], os.environ["CI_OLLAMA_CHAT_MODEL"])
    if arguments:
        return run_tests(slot, command)
    return 0 if slot.check_and_report() else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

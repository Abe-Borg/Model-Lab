"""A stand-in for the model API, for rehearsals.

A rehearsal runs the real agent, containers, gateway, budget and checks, but the "model" is this
script. It costs nothing, needs no key, and shows how ModelLab reports work that is right, wrong,
unfinished or cut off. It says nothing about any real model.

The first half builds the scripts and runs in ModelLab. The second half serves them and runs in a
container, where this file is all there is, so it uses only the standard library.
"""

import itertools
import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = 8081
DONE = "The fix is in place and the tests pass.\n\nSTATUS: COMPLETE"
# In the order trials get them, so that even a short rehearsal shows the endings that matter most.
BEHAVIOURS = (
    "does the job, after a retry",
    "claims success but is wrong",
    "never finishes",
    "runs out of budget",
    "stops early and says so",
    "crashes",
)


# --- Scripts -----------------------------------------------------------------------------------------


def look_around():
    return {"tools": [("Bash", {"command": "ls -R . | head -40 && python -m pytest -q", "description": "Look around"})]}


def write(files):
    """One turn that writes files, the way the agent's Write tool wants them."""
    texts = {name: data.decode("utf-8") for name, data in files.items()}
    return {
        "tools": [
            ("Bash", {"command": f"cat {' '.join(texts)} 2>/dev/null; true", "description": "Read the files"}),
            *(("Write", {"file_path": f"/work/project/{name}", "content": text}) for name, text in texts.items()),
        ]
    }


def run_tests():
    return {"tools": [("Bash", {"command": "python -m pytest -q", "description": "Run the tests"})]}


def scripts(correct, wrong, partial, document=None):
    """The behaviours a rehearsal goes through. The first three arguments map file names to contents.

    The document is a PDF or an image in the project, if it has one. Once the agent has opened it, the gateway
    needs a token count for every call. The first of these counts fails, as any call to the API can.
    """
    read_first = {
        "tools": [
            ("Read", {"file_path": f"/work/project/{name}"})
            for name in sorted({*correct, *wrong})
            if "tests/" not in name
        ]
    }
    open_document = [{"tools": [("Read", {"file_path": f"/work/project/{document}"})]}] if document else []
    return {
        "does the job, after a retry": [
            {**look_around(), "errors_first": 1}, *open_document, {**read_first, "errors_first": 1},
            write(correct), run_tests(), {"text": DONE},
        ],
        "claims success but is wrong": [look_around(), read_first, write(wrong), run_tests(), {"text": DONE}],
        "never finishes": [look_around(), read_first, write(partial), {"hang": True}],
        "runs out of budget": [
            {**look_around(), "output_tokens": 30_000},
            {**read_first, "output_tokens": 30_000},
            {**write(partial), "output_tokens": 30_000},
            *({**run_tests(), "output_tokens": 30_000} for _ in range(40)),
        ],
        "stops early and says so": [
            look_around(), read_first, write(partial),
            {"text": "I did not get to every kind of sheet.\n\nSTATUS: INCOMPLETE: some kinds of sheet are missing"},
        ],
        "crashes": [
            look_around(), read_first,
            {"tools": [("Bash", {"command": "kill -9 $PPID", "description": "Crash the agent"})]},
        ],
    }  # fmt: skip


# --- The server --------------------------------------------------------------------------------------


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    script, numbers, failures, lock = [], itertools.count(1), {}, threading.Lock()

    def log_message(self, *args):
        pass

    def answer(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        size = int(self.headers["content-length"])
        body = json.loads(self.rfile.read(size))
        prompt_tokens = size // 4
        turn = sum(message["role"] == "assistant" for message in body["messages"])
        step = self.script[min(turn, len(self.script) - 1)]
        with self.lock:
            number, failed = next(self.numbers), self.failures.get(turn, 0)
            self.failures[turn] = failed + 1
        if failed < step.get("errors_first", 0):
            error = {"type": "overloaded_error", "message": "Overloaded (scripted)"}
            return self.answer(529, {"type": "error", "error": error})
        if self.path.startswith("/v1/messages/count_tokens"):
            return self.answer(200, {"input_tokens": prompt_tokens})
        if step.get("hang"):
            time.sleep(3600)
        self.stream(body, step, number, prompt_tokens, turn)

    def stream(self, body, step, number, prompt_tokens, turn):
        blocks = [{"type": "text", "text": step["text"]}] if "text" in step else [
            {"type": "tool_use", "id": f"toolu_{number}_{index}", "name": name, "input": arguments}
            for index, (name, arguments) in enumerate(step["tools"])
        ]  # fmt: skip
        cached = 0 if turn == 0 else prompt_tokens * 9 // 10
        written = prompt_tokens - cached
        usage = {
            "input_tokens": 4,
            "cache_read_input_tokens": cached,
            "cache_creation_input_tokens": written,
            "cache_creation": {"ephemeral_5m_input_tokens": written, "ephemeral_1h_input_tokens": 0},
            "output_tokens": 1,
        }
        message = {"id": f"msg_{number}", "type": "message", "role": "assistant", "model": body["model"], "content": []}
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.send_header("connection", "close")
        self.end_headers()
        self.event("message_start", message={**message, "stop_reason": None, "stop_sequence": None, "usage": usage})
        for index, block in enumerate(blocks):
            if block["type"] == "text":
                start, delta = {**block, "text": ""}, {"type": "text_delta", "text": block["text"]}
            else:
                start = {**block, "input": {}}
                delta = {"type": "input_json_delta", "partial_json": json.dumps(block["input"])}
            self.event("content_block_start", index=index, content_block=start)
            self.event("content_block_delta", index=index, delta=delta)
            self.event("content_block_stop", index=index)
        reason = "end_turn" if "text" in step else "tool_use"
        tokens = step.get("output_tokens") or max(len(json.dumps(blocks)) // 4, 20)
        self.event(
            "message_delta", delta={"stop_reason": reason, "stop_sequence": None}, usage={"output_tokens": tokens}
        )
        self.event("message_stop")
        self.close_connection = True

    def event(self, kind, **details):
        self.wfile.write(f"event: {kind}\ndata: {json.dumps({'type': kind, **details})}\n\n".encode())
        self.wfile.flush()


def main():
    with open(sys.argv[1], encoding="utf-8") as file:
        Handler.script = json.load(file)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()

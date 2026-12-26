"""The metering gateway: a trial's only way to the model API, and what enforces its budget.

It runs in a container of its own, next to the agent's. The agent's container can reach nothing else
and holds no API key: the gateway adds the key to each request. Requests and responses otherwise pass
through unchanged. Before a call goes out, the gateway checks that it is the experiment's model and
effort, and that the most it could cost still fits the budget. If not, the call is refused and the
trial ends. Everything it decides is printed as one JSON object per line.

    python -m modellab.gateway

reads its settings as one line of JSON from standard input. It stops when standard input closes, so
nothing can go on spending after ModelLab has exited or crashed. With "test" added, it only asks the API
to count the tokens of one example request, which is free. That shows whether the network, the key and the
model work, and whether the API can count what the agent will send.

Only the standard library is available here.
"""

import contextlib
import hmac
import http.client
import json
import os
import select
import socket
import ssl
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from .budget import Ledger
from .pricing import Unpriceable, ceiling, cost, tokens_from_usage

PORT = 8080
MAX_BODY_BYTES = 32_000_000  # the API's own limit
UPSTREAM_SILENCE_SECONDS = 600
# Claude Code gives up on a call after 300 seconds without a word from the API, and repeats it. A call that was silent
# for this long has failed through the API, whoever hangs up first.
SILENCE_IS_FAILURE_SECONDS = 240
WAIT_FOR_CALLS_IN_FLIGHT_SECONDS = 300
# Answers after which it makes sense to try again. Claude Code does so by itself.
PASSING_API_TROUBLE = {429, 500, 502, 503, 504, 529}

# Request fields whose effect on price is known. Anything else could cost more than was reserved.
KNOWN_FIELDS = {
    "model", "messages", "system", "tools", "tool_choice", "max_tokens", "stream", "metadata",
    "stop_sequences", "temperature", "top_k", "top_p", "thinking", "output_config",
    "context_management", "cache_control",
}  # fmt: skip
COUNTABLE_FIELDS = (
    "model", "messages", "system", "tools", "tool_choice", "thinking", "output_config", "context_management",
    "cache_control",
)  # fmt: skip
TEXT_BLOCKS = {"text", "thinking", "redacted_thinking", "tool_use", "tool_result"}
# The API adds a few hundred tokens of its own to requests with tools.
HIDDEN_PROMPT_TOKENS = 2_000
# Token counts from the API are estimates that "might differ by a small amount".
COUNT_MARGIN = 1.05

CONNECTION_HEADERS = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailer",
    "transfer-encoding", "upgrade", "content-length",
}  # fmt: skip


class Refusal(Exception):
    """A call that must not be made. Ends the trial for the given reason. The numbers go into the log."""

    def __init__(self, reason, message, **numbers):
        super().__init__(message)
        self.reason, self.numbers = reason, numbers


class NotCounted(Exception):
    """The API did not say how long a prompt is. Holds its answer, to pass on to the agent."""

    def __init__(self, status, headers, body):
        super().__init__(f"status {status}: {error_in(body).get('message')}")
        self.status, self.headers, self.body = status, headers, body


class AgentGone(Exception):
    """The agent hung up before it had the whole answer."""


@contextlib.contextmanager
def writing_to_the_agent():
    """Tells a connection that the agent closed from one that the API closed. Both are an OSError."""
    try:
        yield
    except OSError as error:
        raise AgentGone(repr(error)) from None


def has_hung_up(connection):
    try:
        return bool(select.select([connection], [], [], 0)[0]) and connection.recv(1, socket.MSG_PEEK) == b""
    except (OSError, ValueError):  # ValueError: it is closed on this side already
        return True


# --- What a request asks for -------------------------------------------------------------------------


def parse(data):
    """Read a request. A key given twice is refused: the API might read the one that was not checked."""

    def once(pairs):
        if len(dict(pairs)) != len(pairs):
            raise ValueError("a key is given twice")
        return dict(pairs)

    body = json.loads(data, object_pairs_hook=once)
    if not isinstance(body, dict):
        raise ValueError("not a JSON object")
    return body


def walk(value):
    """Yield every object inside a JSON value."""
    if isinstance(value, dict):
        yield value
        value = value.values()
    elif not isinstance(value, list):
        return
    for item in value:
        yield from walk(item)


def efforts(body):
    """Every effort level set anywhere in a request: for the whole request, or for one turn."""
    places = [body, *(message for message in body.get("messages", []) if isinstance(message, dict))]
    found = [(place.get("output_config") or {}).get("effort") for place in places]
    return sorted({effort for effort in found if effort is not None})


def check_request(body, request_class, settings):
    """Refuse a request that is not the experiment's treatment or whose price has no upper bound."""
    if unknown := set(body) - KNOWN_FIELDS:
        raise Refusal("unpriceable", f"the request sets {', '.join(sorted(unknown))}, which has no known price")
    for tool in body.get("tools") or []:
        if tool.get("type", "custom") != "custom":
            raise Refusal("unpriceable", f"the request offers the server tool {tool['type']}")
    for edit in (body.get("context_management") or {}).get("edits", []):
        if not str(edit.get("type")).startswith("clear_"):
            raise Refusal("unpriceable", f"the request asks for context management {edit.get('type')}")
    if type(body.get("max_tokens")) is not int or body["max_tokens"] < 1:
        raise Refusal("unpriceable", "the request has no output limit")
    if body.get("model") != settings["model"]:
        raise Refusal("treatment", f"the request is for {body.get('model')}, not {settings['model']}")
    # Side requests, such as summaries, choose their own effort. They are recorded, not refused.
    if request_class == "main" and efforts(body) != [settings["effort"]]:
        sent = ", ".join(efforts(body)) or "none"
        raise Refusal("treatment", f"the request sets effort {sent}, not {settings['effort']}")


def cache_writes(body):
    """The longest cache lifetime a request asks for, which decides what writing the prompt can cost."""
    lifetimes = {(item["cache_control"] or {}).get("ttl", "5m") for item in walk(body) if item.get("cache_control")}
    return "1h" if lifetimes - {"5m"} else "5m" if lifetimes else None


def is_text_only(body):
    """Whether the size of a request in bytes is an upper bound for its size in tokens.

    A token covers at least one byte of text, and the JSON around it only adds to that. This does not
    hold for images and documents, or for block types this version does not know.
    """

    def blocks(content):
        for block in content if isinstance(content, list) else []:
            yield block
            yield from blocks(block.get("content"))

    contents = [body.get("system"), *(message.get("content") for message in body.get("messages", []))]
    return all(block.get("type") in TEXT_BLOCKS for content in contents for block in blocks(content))


# --- What a response says about its cost -------------------------------------------------------------


class ResponseReader:
    """Follows a response as it passes through, to learn the model, the token usage and how it ended."""

    def __init__(self, streaming):
        self.streaming = streaming
        self.pending = b""
        self.model = self.stop_reason = self.stop_details = self.usage = self.error = None
        self.finished = False

    def feed(self, data):
        self.pending += data
        if self.streaming:
            *lines, self.pending = self.pending.split(b"\n")
            for line in lines:
                if line.startswith(b"data:"):
                    self._event(json.loads(line[5:]))

    def close(self):
        if not self.streaming:
            message = json.loads(self.pending)
            self.model, self.usage, self.finished = message.get("model"), message.get("usage"), True
            self._ended(message)

    def _event(self, event):
        kind = event.get("type")
        if kind == "message_start":
            self.model, self.usage = event["message"].get("model"), dict(event["message"].get("usage") or {})
        elif kind == "message_delta":
            self._ended(event.get("delta") or {})
            # Counts here are totals so far, not additions.
            news = {key: value for key, value in (event.get("usage") or {}).items() if value is not None}
            self.usage = {**(self.usage or {}), **news}
        elif kind == "message_stop":
            self.finished = True
        elif kind == "error":
            self.error = event.get("error") or {}

    def _ended(self, end):
        self.stop_reason = end.get("stop_reason") or self.stop_reason
        self.stop_details = end.get("stop_details") or self.stop_details

    @property
    def refusal(self):
        """What to say about an answer in which the model declined the request. None for any other answer."""
        if self.stop_reason != "refusal":
            return None
        category = self.stop_details.get("category") if isinstance(self.stop_details, dict) else None
        return "the model declined a request" + (f" ({str(category)[:50]})" if category else "")


def same_model(served, requested):
    """Older models answer with a dated name, such as claude-haiku-4-5-20251001."""
    return served == requested or str(served).startswith(requested + "-20")


# --- The gateway -------------------------------------------------------------------------------------


class Gateway:
    def __init__(self, settings, output=sys.stdout):
        self.settings = settings
        self.prices = settings["prices"]
        self.ledger = Ledger(settings["limit_usd"])
        self.output = output
        self.lock = threading.Lock()
        self.calls = 0
        self.sockets = set()  # of calls in flight
        self.finishing = False  # whether ModelLab is cutting them, because the trial is over
        self.refusal = None  # what to say about it, if the model declined the agent's latest request
        self.started = time.monotonic()

    def emit(self, event, **details):
        line = json.dumps({"event": event, "at": round(time.monotonic() - self.started, 3), **details})
        with self.lock:
            print(line, file=self.output, flush=True)

    def stop(self, reason, message, **numbers):
        """End the trial: refuse every further call."""
        if self.ledger.closed is None and self.ledger.close(reason) == reason:
            self.emit("stopped", reason=reason, message=message, **numbers)

    # Talking to the API

    def connect(self, timeout):
        upstream = urlsplit(self.settings["upstream"])
        if upstream.scheme == "http":  # a scripted model on this computer; see cli.py
            return http.client.HTTPConnection(upstream.hostname, upstream.port or 80, timeout=timeout)
        context = ssl.create_default_context()
        if extra := self.settings.get("ca_pem"):
            context.load_verify_locations(cadata=extra)
        port = upstream.port or 443
        if proxy := self.settings.get("proxy"):
            proxy = urlsplit(proxy)
            connection = http.client.HTTPSConnection(proxy.hostname, proxy.port, timeout=timeout, context=context)
            connection.set_tunnel(upstream.hostname, port)
            return connection
        return http.client.HTTPSConnection(upstream.hostname, port, timeout=timeout, context=context)

    def forward_headers(self, headers):
        """The client's headers with its placeholder credentials swapped for the real key."""
        replaced = {"host", "authorization", "x-api-key", "accept-encoding"}
        result = {
            name: value for name, value in headers.items()
            if name.lower() not in CONNECTION_HEADERS and name.lower() not in replaced
        }  # fmt: skip
        result["x-api-key"] = self.settings["api_key"]
        result["accept-encoding"] = "identity"  # usage has to be readable on the way through
        return result

    def count_tokens(self, body, headers):
        """Ask the API how long a prompt is, which is free. Raises NotCounted if it does not say."""
        payload = json.dumps({key: body[key] for key in COUNTABLE_FIELDS if key in body}).encode()
        try:
            connection = self.connect(timeout=30)
            try:
                connection.request("POST", "/v1/messages/count_tokens", payload, self.forward_headers(headers))
                response = connection.getresponse()
                answer = response.read()
            finally:
                connection.close()
        except (OSError, http.client.HTTPException) as error:
            self.emit("count_failed", error=repr(error))
            raise NotCounted(502, {"content-type": "application/json"}, json.dumps(UNREACHABLE).encode()) from None
        try:
            tokens = json.loads(answer)["input_tokens"]
        except (ValueError, TypeError, KeyError):
            tokens = None
        if response.status == 200 and type(tokens) is int:
            self.emit("counted", prompt_tokens=tokens)
            return tokens
        self.emit("count_failed", status=response.status, error=error_in(answer))
        raise NotCounted(response.status, response.headers, answer)

    # Paying for a call

    def reservation(self, body, size, headers):
        """The most a call can cost, as (USD, prompt tokens assumed, how that number was found).

        Raises NotCounted if that depends on a token count that the API may still give when asked again.
        """

        def price(prompt_tokens):
            return ceiling(
                self.prices,
                prompt_tokens=prompt_tokens,
                output_tokens=body["max_tokens"],
                cache_writes=cache_writes(body),
            )

        by_size = size + HIDDEN_PROMPT_TOKENS if is_text_only(body) else None
        # One token per byte is far too high, but costs nothing to work out. Only ask when it matters.
        if by_size is not None and price(by_size) <= self.ledger.available():
            return price(by_size), by_size, "bytes"
        try:
            by_count = int(self.count_tokens(body, headers) * COUNT_MARGIN) + HIDDEN_PROMPT_TOKENS
            return price(by_count), by_count, "counted"
        except NotCounted as failure:
            if failure.status in PASSING_API_TROUBLE:
                raise
            if by_size is not None:
                return price(by_size), by_size, "bytes"
            message = f"the prompt holds images or documents, and the API did not count its tokens ({failure})"
            raise Refusal("unpriceable", message) from None

    def settle(self, call, reserved_usd, max_tokens, reader, outcome, **details):
        """Record what a call cost, or the most it can have cost if that is not known."""
        measured, upper, tokens, problem = 0.0, reserved_usd, None, None
        us_only = bool(reader and reader.usage and reader.usage.get("inference_geo") == "us")
        if outcome in ("rejected", "not sent"):  # the API does not charge for errors
            upper = 0.0
        elif reader and reader.usage is not None:
            try:
                tokens = tokens_from_usage(reader.usage)
                measured = cost(self.prices, tokens, us_only=us_only)
                if outcome == "complete":
                    upper = measured
                else:  # the prompt is known; the output can have been anything up to its limit
                    upper = min(reserved_usd, cost(self.prices, {**tokens, "output": max_tokens}, us_only=us_only))
            except Unpriceable as error:
                problem = str(error)
        elif outcome == "complete":
            problem = "the response has no usage"
        if measured > reserved_usd:
            problem = f"the call cost ${measured:.4f} but only ${reserved_usd:.4f} was reserved"
            upper = measured
        self.ledger.settle(call, upper)
        self.emit(
            "result", call=call, outcome=outcome, tokens=tokens, measured_usd=measured, upper_usd=upper,
            us_only=us_only, served_model=reader.model if reader else None,
            stop_reason=reader.stop_reason if reader else None,
            stop_details=reader.stop_details if reader else None, **details,
        )  # fmt: skip
        if problem:
            self.stop("metering", f"cannot measure spending: {problem}")
        elif reader and reader.model and not same_model(reader.model, self.settings["model"]):
            self.stop("treatment", f"{reader.model} answered, not {self.settings['model']}")

    def cut_calls_in_flight(self):
        self.finishing = True
        with self.lock:
            sockets = list(self.sockets)
        for connected in sockets:
            cut(connected)


def cut(connected):
    """End a connection that another thread is reading from."""
    with contextlib.suppress(OSError):
        connected.shutdown(socket.SHUT_RDWR)


UNREACHABLE = {"type": "error", "error": {"type": "api_error", "message": "ModelLab could not reach the model API"}}


def error_in(body):
    """The error in an answer, shortened. A proxy in between may answer with a web page instead."""
    try:
        return {key: str(value)[:300] for key, value in json.loads(body)["error"].items()}
    except (ValueError, TypeError, KeyError, AttributeError):
        return {"message": body[:300].decode("utf-8", "replace")}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True
    gateway = None  # set by serve()

    def log_message(self, *args):
        pass

    def reply(self, status, body, headers=()):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        for name, value in headers:
            self.send_header(name, value)
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def refuse(self, reason, message):
        """Refuse a call for good. Claude Code retries a 400, but ends at a 402 with this header."""
        self.gateway.emit("refused", reason=reason, message=message)
        error = {"type": "billing_error", "message": f"ModelLab ended this trial: {message}"}
        self.reply(402, {"type": "error", "error": error}, [("x-should-retry", "false")])

    def do_GET(self):
        error = {"type": "not_found_error", "message": "ModelLab only passes on /v1/messages"}
        self.reply(404, {"type": "error", "error": error})

    do_HEAD = do_PUT = do_DELETE = do_PATCH = do_GET

    def do_POST(self):
        path = self.path.partition("?")[0]
        size = self.headers.get("content-length", "")
        if not size.isdigit() or int(size) > MAX_BODY_BYTES:
            self.close_connection = True
            return self.reply(413, {"type": "error", "error": {"type": "request_too_large", "message": "too large"}})
        data = self.rfile.read(int(size))
        expected = f"Bearer {self.gateway.settings['token']}"
        if not hmac.compare_digest(self.headers.get("authorization", "").encode(), expected.encode()):
            return self.reply(401, {"type": "error", "error": {"type": "authentication_error", "message": "no"}})
        if path == "/v1/messages":
            return self.message(data)
        if path == "/v1/messages/count_tokens":
            return self.pass_on_count(data)
        return self.do_GET()

    def pass_on_count(self, data):
        """Token counting is free, so it needs no reservation."""
        connection = self.gateway.connect(timeout=30)
        try:
            connection.request("POST", self.path, data, self.gateway.forward_headers(self.headers))
            response = connection.getresponse()
            self.reply(response.status, json.loads(response.read()))
        except (OSError, http.client.HTTPException, ValueError):
            self.reply(502, {"type": "error", "error": {"type": "api_error", "message": "could not count"}})
        finally:
            connection.close()

    def message(self, data):
        gateway = self.gateway
        request_class = self.headers.get("x-claude-code-request-class", "main")
        if gateway.ledger.closed:
            return self.refuse(gateway.ledger.closed, "the trial has already been stopped")
        try:
            try:
                body = parse(data)
            except (ValueError, RecursionError) as error:
                raise Refusal("unpriceable", f"the request cannot be read: {error}") from None
            if gateway.refusal and body.get("model") != gateway.settings["model"]:
                # Claude Code goes on with another model by itself. That is not the model under test.
                message = f"{gateway.refusal}, and Claude Code asked {body.get('model')} instead"
                raise Refusal("refusal", message)
            check_request(body, request_class, gateway.settings)
            usd, prompt_tokens, basis = gateway.reservation(body, len(data), self.headers)
            with gateway.lock:
                gateway.calls += 1
                call = gateway.calls
            if not gateway.ledger.reserve(call, usd, WAIT_FOR_CALLS_IN_FLIGHT_SECONDS):
                left = max(gateway.ledger.available(), 0.0)
                message = f"the next call could cost ${usd:.4f} and ${left:.4f} is left"
                raise Refusal("budget", message, needed_usd=usd, left_usd=left)
        except Refusal as refusal:
            gateway.stop(refusal.reason, str(refusal), **refusal.numbers)
            return self.refuse(refusal.reason, str(refusal))
        except NotCounted as answer:  # nothing was sent, and the agent may try again
            return self.pass_on(answer.status, answer.headers, answer.body)
        gateway.emit(
            "call", call=call, request_class=request_class, model=body["model"], efforts=efforts(body),
            max_tokens=body["max_tokens"], request_bytes=len(data), cache_writes=cache_writes(body),
            prompt_tokens_assumed=prompt_tokens, basis=basis, reserved_usd=usd,
        )  # fmt: skip
        reader, outcome, details = self.exchange(data)
        gateway.settle(call, usd, body["max_tokens"], reader, outcome, **details)

    def exchange(self, data):
        """Make one call. Returns (reader, outcome, details).

        Outcomes: complete, cut (started but did not finish), rejected (the API answered with an error),
        not sent (no connection), lost (sent, but no answer). For all but the first, details["broken_by"] says
        whose doing it was: the API's (or the network's on the way to it), the agent's, or ModelLab's.
        """
        gateway, began = self.gateway, time.monotonic()
        reader, outcome, details, connected = None, "not sent", {}, None
        self.heard, over, gone = began, threading.Event(), threading.Event()
        connection = gateway.connect(UPSTREAM_SILENCE_SECONDS)
        try:
            connection.connect()
            connected = connection.sock  # http.client forgets it while a response is still arriving
            with gateway.lock:
                gateway.sockets.add(connected)
            threading.Thread(target=self.hang_up_with_the_agent, args=(connected, over, gone), daemon=True).start()
            outcome = "lost"
            connection.request("POST", self.path, data, gateway.forward_headers(self.headers))
            response = connection.getresponse()
            self.heard = time.monotonic()
            details["status"] = response.status
            details["first_byte_seconds"] = round(time.monotonic() - began, 3)
            if response.status != 200:
                outcome = "rejected"
                self.pass_on_error(response, details)
            else:
                outcome = "cut"
                reader = ResponseReader("text/event-stream" in response.headers.get("content-type", ""))
                self.pass_on_response(response, reader)
                if reader.error is None and reader.finished:
                    outcome = "complete"
        except AgentGone as error:
            details["error"] = str(error)[:300]
            gone.set()
            self.close_connection = True
        except (OSError, http.client.HTTPException, ValueError) as error:
            details["error"] = repr(error)[:300]
            if "status" not in details:
                with contextlib.suppress(OSError):
                    self.reply(502, UNREACHABLE)
            self.close_connection = True
        finally:
            over.set()
            with gateway.lock:
                gateway.sockets.discard(connected)
            connection.close()
        if reader and reader.error:
            details["error"] = {key: str(value)[:300] for key, value in reader.error.items()}
        ended = time.monotonic()
        if outcome != "complete":
            silent = ended - self.heard >= SILENCE_IS_FAILURE_SECONDS
            if silent or outcome == "rejected" or (reader and reader.error):  # nobody waits long after an error
                details["broken_by"] = "api"
            elif gateway.finishing:
                details["broken_by"] = "modellab"
            else:
                details["broken_by"] = "agent" if gone.is_set() else "api"
        return reader, outcome, {**details, "seconds": round(ended - began, 3)}

    def hang_up_with_the_agent(self, connected, over, gone):
        """End a call when the agent ends its side. Without this, a silent API would keep the call and its money."""
        while not over.wait(0.25):
            if has_hung_up(self.connection):
                gone.set()
                with self.gateway.lock:
                    if connected in self.gateway.sockets:
                        cut(connected)
                return

    def pass_on_error(self, response, details):
        body = response.read()
        details["error"] = error_in(body)
        self.pass_on(response.status, response.headers, body)

    def pass_on(self, status, headers, body):
        self.send_response(status)
        self.pass_on_headers(headers)
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def pass_on_response(self, response, reader):
        self.send_response(200)
        self.pass_on_headers(response.headers)
        self.send_header("transfer-encoding", "chunked")
        with writing_to_the_agent():
            self.end_headers()
        while data := response.read1(65536):
            self.heard = time.monotonic()
            reader.feed(data)
            self.note_refusal(reader)
            with writing_to_the_agent():
                self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
        reader.close()
        self.note_refusal(reader)
        with writing_to_the_agent():
            self.wfile.write(b"0\r\n\r\n")

    def note_refusal(self, reader):
        """Remember it before the agent has the whole answer, because its next request can come at once."""
        if reader.stop_reason and self.headers.get("x-claude-code-request-class", "main") == "main":
            self.gateway.refusal = reader.refusal

    def pass_on_headers(self, headers):
        for name, value in headers.items():
            if name.lower() not in CONNECTION_HEADERS:
                self.send_header(name, value)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64

    def handle_error(self, request, client_address):
        pass  # clients that hang up are normal; anything about money is in the log


def serve(gateway, address=("0.0.0.0", PORT)):
    """Start serving in the background and return the server."""
    server = Server(address, type("BoundHandler", (Handler,), {"gateway": gateway}))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    gateway.emit("listening", limit_usd=gateway.settings["limit_usd"])
    return server


def finish(gateway, patience=5.0):
    """Cut calls still in flight, wait for them to be recorded, and print the closing entry."""
    gateway.ledger.close("finished")
    give_up = time.monotonic() + patience
    while gateway.ledger.reserved and time.monotonic() < give_up:
        gateway.cut_calls_in_flight()
        time.sleep(0.05)
    gateway.emit("closed", upper_usd=gateway.ledger.spent + sum(gateway.ledger.reserved.values()))


def main():
    settings = json.loads(sys.stdin.readline())
    gateway = Gateway(settings)
    if sys.argv[1:] == ["test"]:
        with contextlib.suppress(NotCounted):  # the entry that it prints says why
            gateway.count_tokens(settings["example"]["body"], settings["example"]["headers"])
        return
    done = threading.Event()

    def out_of_time():
        gateway.stop("deadline", "the trial's time is up")
        done.set()

    def runner_gone():
        sys.stdin.read()  # returns when ModelLab closes its end, or exits
        done.set()

    timer = threading.Timer(settings["deadline_seconds"], out_of_time)
    timer.daemon = True
    timer.start()
    threading.Thread(target=runner_gone, daemon=True).start()
    serve(gateway)
    done.wait()
    finish(gateway)
    sys.stdout.flush()
    os._exit(0)


if __name__ == "__main__":
    main()

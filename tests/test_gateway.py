"""The gateway against a fake API that can misbehave in every way that matters for the budget."""

import http.client
import io
import json
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from modellab import gateway as gw
from modellab.budget import account

ROOT = Path(__file__).resolve().parent.parent
PRICES = {"input": 4, "cache_write_5m": 5, "cache_write_1h": 8, "cache_read": 0.2, "output": 20}
USAGE = {
    "input_tokens": 10,
    "cache_creation_input_tokens": 1000,
    "cache_read_input_tokens": 5000,
    "cache_creation": {"ephemeral_5m_input_tokens": 1000, "ephemeral_1h_input_tokens": 0},
    "output_tokens": 1,
}
# 10 x $4 + 1000 x $5 + 5000 x $0.20 + 200 x $20, per million
USAGE_COST = (40 + 5000 + 1000 + 4000) / 1e6


def sse(*events):
    return b"".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n".encode() for e in events)


def start(model="claude-opus-5-6", usage=USAGE):
    return {"type": "message_start", "message": {"id": "msg_1", "model": model, "usage": usage}}


TEXT = {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "héllo"}}
END = {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 200}}
STOP = {"type": "message_stop"}
GOOD = sse(start(), TEXT, END, STOP)


NOT_COUNTED = {"type": "error", "error": {"type": "invalid_request_error", "message": "Cannot count this"}}
OVERLOADED = {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}


class FakeApi:
    """Answers with whatever the test puts in "answer": a function that is given the request handler."""

    def __init__(self):
        self.requests, self.count, self.answer = [], 100, lambda handler: self.stream(handler, GOOD)
        self.count_trouble = []  # functions like "answer", for the first requests to count tokens
        api = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers["content-length"]))
                api.requests.append((self.path, dict(self.headers), body))
                if self.path.startswith("/v1/messages/count_tokens"):
                    if api.count_trouble:
                        return api.count_trouble.pop(0)(self)
                    status, answer = (200, {"input_tokens": api.count}) if api.count else (400, NOT_COUNTED)
                    api.json(self, status, answer)
                else:
                    api.answer(self)

        # With room for only 5 waiting connections, which is the default, it now and then turned one of 24 away.
        server = type("Server", (ThreadingHTTPServer,), {"request_queue_size": 64})
        self.server = server(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    @staticmethod
    def json(handler, status, answer, **headers):
        data = json.dumps(answer).encode()
        handler.send_response(status)
        handler.send_header("content-type", "application/json")
        handler.send_header("content-length", str(len(data)))
        for name, value in headers.items():
            handler.send_header(name.replace("_", "-"), value)
        handler.end_headers()
        handler.wfile.write(data)

    @staticmethod
    def stream(handler, data, pause=0.0):
        """Send bytes as a stream, optionally with a pause in the middle, then hang up."""
        handler.send_response(200)
        handler.send_header("content-type", "text/event-stream; charset=utf-8")
        handler.send_header("request-id", "req_123")
        handler.send_header("connection", "close")
        handler.end_headers()
        middle = len(data) // 2 + 3  # not at the end of an event, or even of a character
        for part in (data[:middle], data[middle:]):
            handler.wfile.write(part)
            handler.wfile.flush()
            time.sleep(pause)
        handler.close_connection = True

    @property
    def calls(self):
        return [request for request in self.requests if "count_tokens" not in request[0]]


@pytest.fixture
def api():
    fake = FakeApi()
    yield fake
    fake.server.shutdown()
    fake.server.server_close()


class Client:
    def __init__(self, api, **settings):
        self.log = io.StringIO()
        settings = {
            "upstream": api.url, "api_key": "sk-real-key", "token": "placeholder", "model": "claude-opus-5-6",
            "effort": "low", "limit_usd": 1.0, "prices": PRICES, **settings,
        }  # fmt: skip
        self.gateway = gw.Gateway(settings, self.log)
        self.server = gw.serve(self.gateway, ("127.0.0.1", 0))

    def send(self, body=None, path="/v1/messages?beta=true", token="placeholder", **headers):
        """Send a request, and return the connection on which its answer will arrive."""
        body = request() if body is None else body
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=20)
        headers = {"authorization": f"Bearer {token}", "anthropic-beta": "effort-2025-11-24", **headers}
        connection.request("POST", path, body if isinstance(body, bytes) else json.dumps(body), headers)
        return connection

    def post(self, *args, **settings):
        connection = self.send(*args, **settings)
        response = connection.getresponse()
        return response, response.read()

    @property
    def events(self):
        return [json.loads(line) for line in self.log.getvalue().splitlines()]

    def account(self, calls=1):
        """The totals, once the gateway has recorded the outcome of so many calls."""
        give_up = time.monotonic() + 5
        while time.monotonic() < give_up:
            if sum(event["event"] == "result" for event in self.events) >= calls:
                break
            time.sleep(0.01)
        return account(self.events)


def request(**changes):
    body = {
        "model": "claude-opus-5-6",
        "max_tokens": 1000,
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": "hi", "cache_control": {"type": "ephemeral"}}]},
            {"role": "system", "content": "Environment", "output_config": {"effort": "low"}},
        ],
        "output_config": {"effort": "low"},
        "stream": True,
        **changes,
    }
    return {key: value for key, value in body.items() if value is not None}


def test_passes_calls_through_unchanged_and_measures_them(api):
    client = Client(api)
    response, data = client.post(**{"x-claude-code-request-class": "main"})
    assert response.status == 200 and data == GOOD
    assert response.headers["request-id"] == "req_123"

    [(path, headers, body)] = api.calls
    assert path == "/v1/messages?beta=true"
    assert json.loads(body) == request()
    assert headers["anthropic-beta"] == "effort-2025-11-24"
    assert headers["x-api-key"] == "sk-real-key"
    assert "authorization" not in {name.lower() for name in headers}

    totals = client.account()
    assert totals["measured_usd"] == totals["upper_usd"] == pytest.approx(USAGE_COST)
    [call] = totals["calls"]
    assert call["outcome"] == "complete" and call["efforts"] == ["low"] and call["served_model"] == "claude-opus-5-6"
    assert call["tokens"] == {
        "input": 10, "cache_write_5m": 1000, "cache_write_1h": 0, "cache_read": 5000, "output": 200,
    }  # fmt: skip
    assert totals["stopped"] is None


def test_the_key_never_reaches_the_client_or_the_log(api):
    client = Client(api)
    response, data = client.post()
    client.account()
    assert "sk-real-key" not in client.log.getvalue() + data.decode() + str(response.headers)


def test_streams_as_it_arrives(api):
    api.answer = lambda handler: api.stream(handler, GOOD, pause=0.6)
    client = Client(api)
    connection = http.client.HTTPConnection("127.0.0.1", client.server.server_port, timeout=20)
    began = time.monotonic()
    connection.request("POST", "/v1/messages", json.dumps(request()), {"authorization": "Bearer placeholder"})
    first = connection.getresponse().read1(65536)
    assert first and time.monotonic() - began < 0.5


def test_a_call_without_streaming_is_measured_too(api):
    message = {"model": "claude-opus-5-6", "stop_reason": "end_turn", "usage": {**USAGE, "output_tokens": 200}}
    api.answer = lambda handler: api.json(handler, 200, message)
    client = Client(api)
    response, data = client.post(request(stream=None))
    assert json.loads(data) == message
    assert client.account()["measured_usd"] == pytest.approx(USAGE_COST)


def test_refuses_a_call_that_might_not_fit_before_making_it(api):
    client = Client(api, limit_usd=0.04)  # a call can cost $0.035 and does cost $0.010
    assert client.post()[0].status == 200
    response, data = client.post()
    assert response.status == 402 and response.headers["x-should-retry"] == "false"
    assert "trial" in json.loads(data)["error"]["message"]
    assert len(api.calls) == 1
    totals = client.account()
    assert totals["stopped"]["reason"] == "budget"
    assert totals["upper_usd"] == pytest.approx(USAGE_COST)


def test_never_exceeds_the_limit_with_many_calls_at_once(api):
    costly = sse(
        start(usage={**USAGE, "input_tokens": 100, "cache_creation_input_tokens": 0}),
        {**END, "usage": {"output_tokens": 1000}},
        STOP,
    )
    api.answer = lambda handler: api.stream(handler, costly, pause=0.02)
    client = Client(api, limit_usd=0.2)
    results = []
    threads = [threading.Thread(target=lambda: results.append(client.post()[0].status)) for _ in range(24)]
    [thread.start() for thread in threads]
    [thread.join() for thread in threads]
    totals = client.account(len(api.calls))
    assert set(results) == {200, 402}
    assert totals["measured_usd"] == pytest.approx(len(api.calls) * (100 * 4 + 5000 * 0.2 + 1000 * 20) / 1e6)
    assert 0.15 < totals["upper_usd"] <= 0.2


def test_a_long_prompt_is_counted_when_its_size_in_bytes_would_not_fit(api):
    long = request(system=[{"type": "text", "text": "word " * 40_000}])
    api.count = 50_000
    client = Client(api, limit_usd=0.5)  # 200 KB as tokens would be over $1
    assert client.post(long)[0].status == 200
    [call] = client.account()["calls"]
    assert call["basis"] == "counted" and call["prompt_tokens_assumed"] == 54_500
    counted = json.loads(api.requests[0][2])
    assert "max_tokens" not in counted and "stream" not in counted
    api.count = None  # counting fails: fall back to the size, which does not fit
    assert client.post(long)[0].status == 402
    assert len(api.calls) == 1


PAGE = {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": "JVBERi0="}}
READ_A_PAGE = request(
    messages=[{"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": [PAGE]}]}]
)
LONG = request(system=[{"type": "text", "text": "word " * 40_000}])  # as one token per byte, over $1


def test_images_and_documents_need_a_count(api):
    client = Client(api)
    assert client.post(READ_A_PAGE)[0].status == 200
    assert client.account()["calls"][0]["basis"] == "counted"
    api.count = None
    assert client.post(READ_A_PAGE)[0].status == 402
    stopped = client.account()["stopped"]
    assert stopped["reason"] == "unpriceable" and "status 400: Cannot count this" in stopped["message"]
    assert len(api.calls) == 1


WEB_PAGE = b"<html>Try again later</html>"


def web_page(handler, status):
    """What a proxy in between may answer."""
    handler.send_response(status)
    handler.send_header("content-type", "text/html")
    handler.send_header("content-length", str(len(WEB_PAGE)))
    handler.end_headers()
    handler.wfile.write(WEB_PAGE)


def hang_up(handler):
    handler.close_connection = True


@pytest.mark.parametrize("body", [READ_A_PAGE, LONG], ids=["a document", "a long prompt"])
@pytest.mark.parametrize(
    "trouble, status, answer",
    [
        (lambda handler: FakeApi.json(handler, 529, OVERLOADED, retry_after="3"), 529, json.dumps(OVERLOADED).encode()),
        (lambda handler: FakeApi.json(handler, 429, OVERLOADED, retry_after="3"), 429, json.dumps(OVERLOADED).encode()),
        (lambda handler: web_page(handler, 503), 503, WEB_PAGE),
        (hang_up, 502, json.dumps(gw.UNREACHABLE).encode()),
    ],
    ids=["overloaded", "too many requests", "a web page", "no answer"],
)
def test_when_counting_fails_for_the_moment_the_agent_can_try_again(api, trouble, status, answer, body):
    api.count_trouble = [trouble]
    client = Client(api, limit_usd=0.5)
    response, data = client.post(body)
    assert response.status == status and data == answer
    assert response.headers["retry-after"] == ("3" if status in (429, 529) else None)
    # Without a price nothing is sent, but the trial is not over.
    totals = client.account(0)
    assert api.calls == [] and totals["calls"] == [] and totals["stopped"] is None
    assert client.post(body)[0].status == 200
    assert client.account()["calls"][0]["basis"] == "counted"


@pytest.mark.parametrize("body", [READ_A_PAGE, LONG], ids=["a document", "a long prompt"])
def test_trying_to_count_again_does_not_get_around_the_limit(api, body):
    api.count_trouble = [hang_up] * 3
    api.count = 200_000  # at $5 per million more than $1
    client = Client(api, limit_usd=0.5)
    assert [client.post(body)[0].status for _ in range(5)] == [502, 502, 502, 402, 402]
    assert api.calls == [] and client.account(0)["stopped"]["reason"] == "budget"


@pytest.mark.parametrize(
    "changes, reason",
    [
        ({"model": "claude-haiku-5-5"}, "treatment"),
        ({"output_config": {"effort": "high"}}, "treatment"),
        ({"output_config": None, "messages": []}, "treatment"),
        ({"speed": "fast"}, "unpriceable"),
        ({"fallbacks": "default"}, "unpriceable"),
        ({"tools": [{"type": "web_search_20260318", "name": "web_search"}]}, "unpriceable"),
        ({"context_management": {"edits": [{"type": "compact_20260112"}]}}, "unpriceable"),
        ({"max_tokens": None}, "unpriceable"),
    ],
)
def test_ends_the_trial_when_a_call_is_not_the_treatment_or_has_no_price(api, changes, reason):
    client = Client(api)
    assert client.post(request(**changes))[0].status == 402
    assert client.post()[0].status == 402  # and nothing more after that
    assert api.requests == []
    totals = client.account(0)
    assert totals["stopped"]["reason"] == reason and totals["upper_usd"] == 0


@pytest.mark.parametrize(
    "data",
    [
        json.dumps(request()).replace('"max_tokens": 1000', '"max_tokens": 128000, "max_tokens": 1').encode(),
        json.dumps(request()).replace('"effort": "low"', '"effort": "max", "effort": "low"').encode(),
        b"[" * 100_000,
        b"[]",
        b"max_tokens=1",
    ],
)
def test_a_request_that_could_be_read_in_two_ways_is_refused(api, data):
    client = Client(api)
    assert client.post(data)[0].status == 402
    assert api.requests == [] and client.account(0)["stopped"]["reason"] == "unpriceable"


def test_side_requests_may_use_another_effort_and_are_recorded(api):
    client = Client(api)
    body = request(output_config={"effort": "medium"}, messages=[])
    assert client.post(body, **{"x-claude-code-request-class": "auxiliary"})[0].status == 200
    [call] = client.account()["calls"]
    assert call["request_class"] == "auxiliary" and call["efforts"] == ["medium"]


def test_api_errors_are_passed_on_and_cost_nothing(api):
    error = {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}
    api.answer = lambda handler: api.json(handler, 529, error, retry_after="3", x_should_retry="true")
    client = Client(api)
    response, data = client.post()
    assert response.status == 529 and json.loads(data) == error
    assert response.headers["retry-after"] == "3" and response.headers["x-should-retry"] == "true"
    totals = client.account()
    assert totals["upper_usd"] == 0 and totals["stopped"] is None
    assert totals["calls"][0]["outcome"] == "rejected" and totals["calls"][0]["error"]["type"] == "overloaded_error"


def test_a_stream_that_breaks_off_counts_at_the_most_it_can_have_cost(api):
    api.answer = lambda handler: api.stream(handler, sse(start(), TEXT))
    client = Client(api)
    client.post()
    totals = client.account()
    assert totals["calls"][0]["outcome"] == "cut"
    assert totals["measured_usd"] == pytest.approx((40 + 5000 + 1000 + 1 * 20) / 1e6)
    assert totals["upper_usd"] == pytest.approx((40 + 5000 + 1000 + 1000 * 20) / 1e6)
    assert totals["stopped"] is None  # a broken connection is not a reason to end the trial


def test_an_error_in_the_middle_of_a_stream_is_not_success(api):
    api.answer = lambda handler: api.stream(handler, sse(start(), {"type": "error", "error": {"type": "api_error"}}))
    client = Client(api)
    client.post()
    [call] = client.account()["calls"]
    assert call["outcome"] == "cut" and call["error"] == {"type": "api_error"}


def test_no_answer_at_all_counts_the_whole_reservation(api):
    def hang_up(handler):
        handler.close_connection = True
        handler.connection.close()

    api.answer = hang_up
    client = Client(api)
    assert client.post()[0].status == 502
    totals = client.account()
    assert totals["calls"][0]["outcome"] == "lost"
    assert totals["upper_usd"] == totals["calls"][0]["reserved_usd"] > 0


def test_an_unreachable_api_costs_nothing(api):
    client = Client(api, upstream="http://127.0.0.1:9")
    assert client.post()[0].status == 502
    totals = client.account()
    assert totals["calls"][0]["outcome"] == "not sent" and totals["upper_usd"] == 0


@pytest.mark.parametrize(
    "answer",
    [
        sse({"type": "message_start", "message": {"model": "claude-opus-5-6"}}, STOP),
        sse(start(usage={**USAGE, "server_tool_use": {"web_search_requests": 1}}), END, STOP),
        sse(start(usage={**USAGE, "speed": "fast"}), END, STOP),
        sse(start(usage={**USAGE, "iterations": [{"type": "fallback_message"}, {"type": "message"}]}), END, STOP),
        sse(start(usage={**USAGE, "input_tokens": 900_000}), END, STOP),  # more than was reserved
    ],
    ids=["no usage", "server tools", "fast mode", "several attempts", "over the reservation"],
)
def test_ends_the_trial_when_spending_cannot_be_measured(api, answer):
    api.answer = lambda handler: api.stream(handler, answer)
    client = Client(api)
    client.post()
    totals = client.account()
    assert totals["upper_usd"] >= totals["calls"][0]["reserved_usd"]
    assert client.post()[0].status == 402
    assert client.account()["stopped"]["reason"] == "metering"


def test_ends_the_trial_when_another_model_answers(api):
    api.answer = lambda handler: api.stream(handler, sse(start(model="claude-opus-4-8"), END, STOP))
    client = Client(api)
    client.post()
    client.account()
    assert client.post()[0].status == 402
    assert client.account()["stopped"]["reason"] == "treatment"


# --- When the model declines -------------------------------------------------------------------------

DECLINED = {"type": "refusal", "category": "cyber", "explanation": "This could enable cyber harm."}
REFUSAL = {
    "type": "message_delta",
    "delta": {"stop_reason": "refusal", "stop_details": DECLINED},
    "usage": {"output_tokens": 200},
}


@pytest.mark.parametrize("streaming", [True, False])
def test_another_model_is_never_called_after_a_refusal_and_that_is_no_mistake_of_the_experiment(api, streaming):
    message = {"model": "claude-opus-5-6", "stop_reason": "refusal", "stop_details": DECLINED,
               "usage": {**USAGE, "output_tokens": 200}}  # fmt: skip
    api.answer = lambda handler: (
        api.stream(handler, sse(start(), TEXT, REFUSAL, STOP)) if streaming else api.json(handler, 200, message)
    )
    client = Client(api)
    assert client.post(request(stream=streaming))[0].status == 200
    assert client.post(request(stream=streaming))[0].status == 200  # Claude Code first tries the same model again
    assert client.post(request(model="claude-opus-4-8"))[0].status == 402  # and then another one
    assert client.post()[0].status == 402  # which ends the trial
    assert len(api.calls) == 2
    totals = client.account(2)
    assert totals["upper_usd"] == totals["measured_usd"] == pytest.approx(2 * USAGE_COST)  # refusals are paid for
    assert totals["stopped"]["reason"] == "refusal"
    assert totals["stopped"]["message"] == (
        "the model declined a request (cyber), and Claude Code asked claude-opus-4-8 instead"
    )
    assert [call["stop_details"] for call in totals["calls"]] == [DECLINED] * 2


@pytest.mark.parametrize("details", [None, {"category": None}, "cyber"])
def test_a_refusal_needs_no_explanation(api, details):
    end = {**REFUSAL, "delta": {"stop_reason": "refusal", "stop_details": details}}
    api.answer = lambda handler: api.stream(handler, sse(start(), end, STOP))
    client = Client(api)
    client.post()
    client.post(request(model="claude-opus-4-8"))
    stopped = client.account()["stopped"]
    assert stopped["message"] == "the model declined a request, and Claude Code asked claude-opus-4-8 instead"


def test_a_refusal_that_was_overcome_excuses_no_other_model(api):
    client = Client(api)
    api.answer = lambda handler: api.stream(handler, sse(start(), REFUSAL, STOP))
    client.post()
    api.answer = lambda handler: api.stream(handler, GOOD)
    client.post()
    assert client.post(request(model="claude-opus-4-8"))[0].status == 402
    assert client.account(2)["stopped"]["reason"] == "treatment"


def test_a_refused_side_request_does_not_excuse_another_model(api):
    client = Client(api)
    api.answer = lambda handler: api.stream(handler, sse(start(), REFUSAL, STOP))
    client.post(**{"x-claude-code-request-class": "auxiliary"})
    client.post(request(model="claude-opus-4-8"))
    assert client.account()["stopped"]["reason"] == "treatment"


def test_us_only_inference_costs_more(api):
    api.answer = lambda handler: api.stream(handler, sse(start(usage={**USAGE, "inference_geo": "us"}), END, STOP))
    client = Client(api)
    client.post()
    assert client.account()["measured_usd"] == pytest.approx(USAGE_COST * 1.1)


# --- Whose doing it was ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "answer, outcome",
    [
        (lambda handler: FakeApi.json(handler, 529, OVERLOADED), "rejected"),
        (hang_up, "lost"),
        (lambda handler: FakeApi.stream(handler, sse(start(), TEXT)), "cut"),
        (lambda handler: FakeApi.stream(handler, sse(start(), {"type": "error", "error": {}})), "cut"),
    ],
    ids=["an error", "no answer", "a broken stream", "an error in a stream"],
)
def test_the_log_says_when_a_call_failed_through_the_api(api, answer, outcome):
    api.answer = answer
    client = Client(api)
    client.post()
    [call] = client.account()["calls"]
    assert (call["outcome"], call["broken_by"]) == (outcome, "api")


def test_hanging_up_after_an_error_does_not_make_it_the_agents(api):
    broken = sse(start(), {"type": "error", "error": {"type": "overloaded_error"}})
    api.answer = lambda handler: api.stream(handler, broken + b": and then nothing", pause=2)
    client = Client(api)
    connection = client.send()
    response, data = connection.getresponse(), b""
    while b"overloaded_error" not in data:
        data += response.read1()
    connection.sock.shutdown(gw.socket.SHUT_RDWR)
    [call] = client.account()["calls"]
    assert (call["outcome"], call["broken_by"]) == ("cut", "api")


def test_the_budget_stop_says_how_much_was_missing(api):
    client = Client(api, limit_usd=0.04)
    client.post()
    client.post()
    stopped = client.account()["stopped"]
    assert stopped["left_usd"] == pytest.approx(0.04 - USAGE_COST) and stopped["needed_usd"] > stopped["left_usd"]


@pytest.mark.parametrize("answering", [True, False])
@pytest.mark.parametrize("patience, broken_by", [(240, "agent"), (0.5, "api")])
def test_a_call_ends_when_the_agent_gives_up_on_it(api, monkeypatch, answering, patience, broken_by):
    """After a long silence the agent is right to give up. Either way the call counts, and its money is not held."""
    monkeypatch.setattr(gw, "SILENCE_IS_FAILURE_SECONDS", patience)
    api.answer = (lambda handler: api.stream(handler, GOOD, pause=4)) if answering else (lambda handler: time.sleep(4))
    client = Client(api)
    connection, began = client.send(), time.monotonic()
    if answering:
        assert connection.getresponse().read1()
    time.sleep(1)
    connection.sock.shutdown(gw.socket.SHUT_RDWR)
    connection.close()
    totals = client.account()
    [call] = totals["calls"]
    if sys.platform != "win32":  # where the API has to end the call; see check_that_it_was_cut
        assert time.monotonic() - began < 3
    assert (call["outcome"], call["broken_by"]) == ("cut" if answering else "lost", broken_by)
    assert client.gateway.ledger.reserved == {}
    assert totals["upper_usd"] == pytest.approx(
        (40 + 5000 + 1000 + 1000 * 20) / 1e6 if answering else call["reserved_usd"]
    )


def finish_during_a_call(api, client, answering, patience=2):
    """Finish while the API is silent, in the middle of its answer or before it. Returns the call as it was counted."""
    api.answer = (lambda handler: api.stream(handler, GOOD, pause=8)) if answering else (lambda handler: time.sleep(8))
    connection = client.send()
    if answering:
        response = connection.getresponse()
        assert response.status == 200 and response.read1()  # so the gateway has read the first half
    give_up = time.monotonic() + 10
    while not api.calls and time.monotonic() < give_up:
        time.sleep(0.01)
    assert len(api.calls) == 1
    gw.finish(client.gateway, patience)
    *_, closed = events = client.events
    [call] = account(events)["calls"]
    connection.close()
    assert closed["event"] == "closed" and closed["upper_usd"] == pytest.approx(call["upper_usd"])
    return call


def check_that_it_was_cut(call, answering):
    # The gateway runs in a Linux container. There, shutting a socket down wakes the thread that reads from it. On
    # Windows it does not, so all that can be checked is that the call counts in full.
    if sys.platform == "win32" and call["outcome"] == "unknown":
        assert call["upper_usd"] == call["reserved_usd"]
    elif answering:  # the prompt is known, and the answer can have been anything up to its limit
        assert call["outcome"] == "cut" and call["upper_usd"] == pytest.approx((40 + 5000 + 1000 + 1000 * 20) / 1e6)
    else:
        assert call["outcome"] == "lost" and call["upper_usd"] == call["reserved_usd"]


@pytest.mark.parametrize("answering", [True, False])
def test_finishing_cuts_calls_in_flight_and_still_counts_them(api, answering):
    check_that_it_was_cut(finish_during_a_call(api, Client(api), answering), answering)


@pytest.mark.parametrize("answering", [True, False])
def test_a_call_that_cannot_be_cut_counts_in_full(api, answering, monkeypatch):
    client = Client(api)
    monkeypatch.setattr(client.gateway, "cut_calls_in_flight", lambda: None)
    call = finish_during_a_call(api, client, answering, patience=0.2)
    assert call["outcome"] == "unknown" and call["upper_usd"] == call["reserved_usd"] > 0


def test_a_log_that_stops_short_counts_open_calls_in_full(api):
    client = Client(api)
    client.post()
    client.account()
    events = [event for event in client.events if event["event"] != "result"]
    totals = account(events)
    assert totals["calls"][0]["outcome"] == "unknown"
    assert totals["upper_usd"] == totals["calls"][0]["reserved_usd"]


def test_only_the_trials_own_token_and_only_two_endpoints(api):
    client = Client(api)
    assert client.post(token="guess")[0].status == 401
    for path in ("/v1/files", "http://elsewhere.example/v1/messages", "/v1/messages/batches", "/v1/messages/"):
        assert client.post(path=path)[0].status == 404
    assert api.requests == []
    response, data = client.post(path="/v1/messages/count_tokens")
    assert response.status == 200 and json.loads(data) == {"input_tokens": 100}


def test_one_hour_cache_writes_reserve_more(api):
    client = Client(api)
    client.post()
    marked = {"type": "text", "text": "hi", "cache_control": {"type": "ephemeral", "ttl": "1h"}}
    client.post(request(messages=[{"role": "user", "content": [marked]}]))
    first, second = client.account(2)["calls"]
    assert (first["cache_writes"], second["cache_writes"]) == ("5m", "1h")
    assert second["reserved_usd"] > first["reserved_usd"]


# --- As a process of its own, the way it runs in its container ---------------------------------------


def run_gateway(api, *arguments, **settings):
    settings = {
        "upstream": api.url, "api_key": "sk-real-key", "token": "placeholder", "model": "claude-opus-5-6",
        "effort": "low", "limit_usd": 1.0, "prices": PRICES, "deadline_seconds": 30, **settings,
    }  # fmt: skip
    process = subprocess.Popen(
        [sys.executable, "-m", "modellab.gateway", *arguments],
        cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    )  # fmt: skip
    process.stdin.write(json.dumps(settings) + "\n")
    process.stdin.flush()
    return process


@pytest.mark.parametrize("how", ["ModelLab goes away", "time is up"])
def test_the_process_ends_with_modellab_or_at_its_deadline(api, how):
    process = run_gateway(api, deadline_seconds=0.2 if how == "time is up" else 30)
    assert json.loads(process.stdout.readline())["event"] == "listening"
    if how == "ModelLab goes away":
        process.stdin.close()
    events = [json.loads(line) for line in process.stdout]
    assert process.wait(10) == 0
    assert events[-1]["event"] == "closed"
    assert [event["reason"] for event in events if event["event"] == "stopped"] == (
        ["deadline"] if how == "time is up" else []
    )


def test_one_free_call_shows_whether_the_api_can_count_what_the_agent_sends(api):
    edits = {"edits": [{"type": "clear_thinking_20251015", "keep": "all"}]}
    body = {**READ_A_PAGE, "context_management": edits, "metadata": {"user_id": "u"}}
    headers = {"anthropic-beta": "effort-2025-11-24", "anthropic-version": "2023-06-01", "X-Api-Key": "rehearsal"}
    example = {"headers": {**headers, "Host": "model:8081", "Content-Length": "9999"}, "body": body}
    process = run_gateway(api, "test", example=example)
    assert json.loads(process.communicate()[0]) == {
        "event": "counted",
        "at": pytest.approx(0, abs=5),
        "prompt_tokens": 100,
    }
    [(path, sent, counted)] = api.requests
    assert path == "/v1/messages/count_tokens" and sent["x-api-key"] == "sk-real-key"
    assert "rehearsal" not in str(sent) and sent["anthropic-beta"] == headers["anthropic-beta"]

    # The same as in a trial, where the agent sends that request and the gateway needs a count for it.
    client = Client(api)
    assert client.post(body, **headers)[0].status == 200
    in_a_trial = api.requests[1]
    assert (in_a_trial[0], in_a_trial[2]) == (path, counted)
    assert in_a_trial[1]["anthropic-beta"] == sent["anthropic-beta"]

    api.count = None
    answer = json.loads(run_gateway(api, "test", example=example).communicate()[0])
    assert answer["event"] == "count_failed" and answer["status"] == 400

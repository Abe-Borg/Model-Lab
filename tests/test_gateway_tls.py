"""The gateway's way out of a company network: its own certificate authority, and a proxy."""

import shutil
import socket
import ssl
import subprocess
import threading

import pytest
from test_gateway import Client, FakeApi, check_that_it_was_cut, finish_during_a_call

openssl = shutil.which("openssl")
pytestmark = pytest.mark.skipif(not openssl, reason="needs openssl to make a certificate")


@pytest.fixture(scope="module")
def certificate(tmp_path_factory):
    folder = tmp_path_factory.mktemp("tls")
    subprocess.run(
        [openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=localhost",
         "-addext", "subjectAltName=DNS:localhost", "-keyout", folder / "key.pem", "-out", folder / "certificate.pem"],
        check=True, capture_output=True,
    )  # fmt: skip
    return folder / "certificate.pem", folder / "key.pem"


@pytest.fixture
def secure_api(certificate):
    fake = FakeApi()
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(*certificate)
    fake.server.socket = context.wrap_socket(fake.server.socket, server_side=True)
    fake.url = f"https://localhost:{fake.server.server_port}"
    yield fake
    fake.server.shutdown()
    fake.server.server_close()


@pytest.fixture
def proxy():
    """A minimal CONNECT proxy, which notes where it was asked to connect to."""
    listener, asked = socket.create_server(("127.0.0.1", 0)), []

    def pump(source, target):
        try:
            while data := source.recv(65536):
                target.sendall(data)
            target.shutdown(socket.SHUT_WR)
        except OSError:
            pass

    def serve():
        while True:
            try:
                client, _ = listener.accept()
            except OSError:
                return
            request = b""
            while b"\r\n\r\n" not in request:
                request += client.recv(4096)
            asked.append(request.split()[1].decode())
            upstream = socket.create_connection(("127.0.0.1", int(asked[-1].rpartition(":")[2])))
            client.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
            threading.Thread(target=pump, args=(client, upstream), daemon=True).start()
            threading.Thread(target=pump, args=(upstream, client), daemon=True).start()

    threading.Thread(target=serve, daemon=True).start()
    yield f"http://127.0.0.1:{listener.getsockname()[1]}", asked
    listener.close()


def test_an_unknown_certificate_is_refused_and_costs_nothing(secure_api):
    client = Client(secure_api)
    response, _ = client.post()
    [call] = client.account()["calls"]
    assert response.status == 502
    assert call["outcome"] == "not sent" and call["upper_usd"] == 0
    assert "CERTIFICATE_VERIFY_FAILED" in call["error"]
    assert secure_api.requests == []


def test_a_company_certificate_can_be_added(secure_api, certificate):
    client = Client(secure_api, ca_pem=certificate[0].read_text())
    response, _ = client.post()
    assert response.status == 200
    assert client.account()["calls"][0]["outcome"] == "complete"


@pytest.mark.parametrize("answering", [True, False])
def test_calls_in_flight_are_cut_here_too(secure_api, certificate, answering):
    client = Client(secure_api, ca_pem=certificate[0].read_text())
    check_that_it_was_cut(finish_during_a_call(secure_api, client, answering), answering)


def test_calls_can_go_through_a_proxy_that_only_sees_the_host(secure_api, certificate, proxy):
    address, asked = proxy
    client = Client(secure_api, ca_pem=certificate[0].read_text(), proxy=address)
    response, _ = client.post()
    assert response.status == 200 and len(secure_api.calls) == 1
    assert asked == [f"localhost:{secure_api.server.server_port}"]

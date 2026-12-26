"""The command line, up to the point where Docker or money would be needed."""

import datetime

import pytest
from conftest import EXPERIMENT_FILE

from modellab import cli, config, containers, freeze, pricing

FAKE_KEY = "sk-ant-api03-only-for-tests"


@pytest.fixture(autouse=True)
def nothing_real(monkeypatch, tmp_path):
    """No test here may reach Docker, the network or an API key."""

    def forbidden(*args, **kwargs):
        raise AssertionError("this must not be reached")

    monkeypatch.setattr(containers, "docker", forbidden)
    monkeypatch.setattr(containers.urllib.request, "urlopen", forbidden)
    monkeypatch.delenv(cli.KEY, raising=False)
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def run(capsys):
    def command(*arguments):
        code = cli.main(["run", str(EXPERIMENT_FILE), *arguments])
        return code, *capsys.readouterr()

    return command


def test_without_authorization_only_the_plan_is_shown(run, monkeypatch):
    monkeypatch.setenv(cli.KEY, FAKE_KEY)  # a key alone is no permission to spend
    code, output, _ = run()
    assert code == 2
    assert "Worst case $18.00 and 2.0 hours" in output and "Nothing was run or spent" in output
    assert "the synthetic project" in output and "--authorize-usd 18.00" in output


@pytest.mark.parametrize("amount", ["5.99", "0", "-1", "nan", "inf"])
def test_the_authorization_must_cover_one_trial_of_each_arm(run, monkeypatch, amount):
    monkeypatch.setenv(cli.KEY, FAKE_KEY)
    code, _, errors = run("--authorize-usd", amount)
    assert code == 1 and "must cover at least one trial of each arm, which is $6.00" in errors


def test_authorization_without_a_key_does_nothing(run):
    code, _, errors = run("--authorize-usd", "18")
    assert code == 1 and f"{cli.KEY} is not set" in errors


@pytest.mark.parametrize("key", ["sk-ant-oat01-a-subscription-token", "something else"])
def test_only_api_keys_are_accepted_and_a_wrong_one_is_not_repeated(run, monkeypatch, key):
    monkeypatch.setenv(cli.KEY, key)
    code, output, errors = run("--authorize-usd", "18")
    assert code == 1 and "does not look like a Claude Console API key" in errors
    assert key not in output + errors


def test_the_usual_api_key_variable_is_never_used(run, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_KEY)
    code, _, errors = run("--authorize-usd", "18")
    assert code == 1 and f"{cli.KEY} is not set" in errors


def test_old_prices_cannot_support_a_limit(run, monkeypatch):
    monkeypatch.setenv(cli.KEY, FAKE_KEY)
    table = pricing.load_prices()
    old = (datetime.datetime.now(datetime.UTC).date() - datetime.timedelta(days=91)).isoformat()
    monkeypatch.setattr(pricing, "load_prices", lambda: {**table, "as_of": old})
    code, _, errors = run("--authorize-usd", "18")
    assert code == 1 and "over 90 days ago" in errors


def test_a_model_without_a_price_cannot_be_limited(run, monkeypatch):
    monkeypatch.setattr(
        pricing, "load_prices", lambda: {**pricing.json.loads(pricing.PRICE_FILE.read_text()), "models": {}}
    )
    code, _, errors = run()
    assert code == 1 and "no price for claude-opus-5-6" in errors


def test_private_code_needs_its_own_permission(run, monkeypatch):
    monkeypatch.setenv(cli.KEY, FAKE_KEY)
    load = config.load_experiment

    def private(path):
        experiment = load(path)
        object.__setattr__(experiment.benchmark, "data_class", "private")
        return experiment

    monkeypatch.setattr(config, "load_experiment", private)
    code, output, errors = run("--authorize-usd", "18")
    assert code == 1 and "--upload-private-code" in errors and "the private project" in output


def test_a_changed_benchmark_does_not_run(run, monkeypatch):
    def changed(benchmark):
        raise freeze.ModelLabError("not what was frozen")

    monkeypatch.setattr(freeze, "verify_lock", changed)
    code, _, errors = run("--authorize-usd", "18")
    assert code == 1 and "not what was frozen" in errors


def test_known_answers_are_only_reused_for_the_very_same_checks(monkeypatch):
    benchmark = config.load_experiment(EXPERIMENT_FILE).benchmark
    lock, asked = freeze.verify_lock(benchmark), []

    def run_controls(benchmark, lock, image):
        asked.append(image)
        return [{"name": "one", "as_expected": image != "bad"}]

    monkeypatch.setattr(cli.verify, "run_controls", run_controls)
    cli.controls(benchmark, lock, {"tag": "a"}, fresh=False)
    cli.controls(benchmark, lock, {"tag": "a"}, fresh=False)
    assert asked == ["a"]
    cli.controls(benchmark, lock, {"tag": "a"}, fresh=True)
    cli.controls(benchmark, lock, {"tag": "b"}, fresh=False)
    cli.controls(benchmark, {**lock, "fingerprint": "sha256:other"}, {"tag": "b"}, fresh=False)
    assert asked == ["a", "a", "b", "b"]
    for _ in range(2):  # a failure is never remembered as a success
        with pytest.raises(cli.ModelLabError, match="cannot be trusted: wrong result for one"):
            cli.controls(benchmark, lock, {"tag": "bad"}, fresh=False)


@pytest.fixture
def tried(monkeypatch):
    """Gets to the last step before money is spent. Returns what the API was tried with, and what it answers."""
    monkeypatch.setenv(cli.KEY, FAKE_KEY)
    prepared = {"agent": {"tag": "agent:1"}}
    monkeypatch.setattr(cli, "set_up", lambda experiment: (prepared, freeze.verify_lock(experiment.benchmark)))

    def examples(rehearsal, agent_image):
        assert rehearsal.rehearsal and rehearsal.access == {} and agent_image == prepared["agent"]
        return [{"example": arm.effort} for arm in rehearsal.experiment.arms]

    monkeypatch.setattr(cli.runner.Run, "examples", examples)
    settings, answers = [], []

    def try_gateway(given):
        settings.append(given)
        return answers.pop(0)

    monkeypatch.setattr(containers, "try_gateway", try_gateway)
    return settings, answers


def test_a_network_that_inspects_https_gets_a_hint(run, tried):
    tried[1].append("SSLCertVerificationError(1, '[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed')")
    code, output, errors = run("--authorize-usd", "18")
    assert code == 1 and "MODELLAB_CA_FILE" in errors and FAKE_KEY not in output + errors


def test_nothing_is_spent_unless_the_api_can_count_the_requests_of_every_arm(run, tried, monkeypatch):
    settings, answers = tried
    answers.extend([None, "status 400: context_management: Extra inputs are not permitted"])
    monkeypatch.setattr(cli, "execute", lambda current, prepared: pytest.fail("this would have spent money"))
    code, output, errors = run("--authorize-usd", "18")
    assert code == 1 and "the model API cannot be used: status 400: context_management" in errors
    assert [(given["effort"], given["example"]) for given in settings] == [
        ("low", {"example": "low"}), ("medium", {"example": "medium"}),
    ]  # fmt: skip
    assert all(given["api_key"] == FAKE_KEY for given in settings) and FAKE_KEY not in output + errors

    answers.extend([None, None])
    monkeypatch.setattr(cli, "execute", lambda current, prepared: 0)
    assert run("--authorize-usd", "18")[0] == 0


def test_help_and_mistakes(capsys):
    for arguments in (["--help"], ["run", "--help"]):
        with pytest.raises(SystemExit) as ended:
            cli.main(arguments)
        assert ended.value.code == 0
    assert cli.main(["check", "nowhere.toml"]) == 1
    assert "cannot read" in capsys.readouterr().err

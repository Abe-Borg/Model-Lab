"""Settings are read strictly, so that a typing mistake cannot quietly change an experiment."""

import pytest
from conftest import EXPERIMENT_FILE

from modellab import ModelLabError, config


@pytest.fixture
def copy(copied):
    """A way to edit one of the files and load the experiment again."""

    def edit(name, old, new):
        path = next(copied.rglob(name))
        text = path.read_text(encoding="utf-8")
        assert old in text
        path.write_text(text.replace(old, new, 1), encoding="utf-8")
        return config.load_experiment(copied / "experiments" / EXPERIMENT_FILE.name)

    return edit


def test_the_experiment_compares_effort_and_nothing_else():
    experiment = config.load_experiment(EXPERIMENT_FILE)
    assert [(arm.name, arm.effort) for arm in experiment.arms] == [("low", "low"), ("medium", "medium")]
    assert set(config.Arm.__dataclass_fields__) == {"name", "effort"}
    assert sum(check.points for check in experiment.benchmark.checks) == 100


@pytest.mark.parametrize(
    ("file", "old", "new", "message"),
    [
        ("low-vs-medium.toml", "repeats = 3", "repeat = 3", "'repeats' is missing"),
        ("low-vs-medium.toml", "repeats = 3", "repeats = 0", "must be more than 0"),
        ("low-vs-medium.toml", "repeats = 3", "repeats = 3\nextra = 1", "unknown setting 'extra'"),
        ("low-vs-medium.toml", 'effort = "medium"', 'effort = "Medium"', "must be one of low, medium"),
        ("low-vs-medium.toml", 'name = "medium"', 'name = "low"', "'low' appears twice"),
        ("low-vs-medium.toml", 'harness = "claude-code"', 'harness = "other"', "must be one of claude-code"),
        ("low-vs-medium.toml", "seed = 1", "seed = ", "not valid TOML"),
        ("low-vs-medium.toml", "pdf-rotation", "nowhere", "cannot read"),
        ("benchmark.toml", "usd = 3.00", 'usd = "3"', "'usd' must be a float"),
        ("benchmark.toml", "usd = 3.00", "usd = inf", "must be more than 0"),
        ("benchmark.toml", 'data_class = "synthetic"', 'data_class = "secret"', "must be one of synthetic"),
        ("benchmark.toml", "sha256 = \"50c0", "sha256 = \"zzzz", "64-digit sha256"),
        ("benchmark.toml", 'id = "rotated-90"', 'id = "rotated-91"', "unknown check rotated-90"),
    ],
)  # fmt: skip
def test_mistakes_are_reported(copy, file, old, new, message):
    with pytest.raises(ModelLabError, match=message):
        copy(file, old, new)


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        ('fails = []', 'fails = ["rotated-90"]', "a correct solution that fails nothing"),
        ('  "rotated-90", "rotated-180", "rotated-270", "rotation-inherited"', '  "rotated-90"', "exactly the outcome checks"),
        ('fails = ["crop-beyond-media"]', 'fails = ["rotated-90"]', None),
        ('fails = ["existing-markups-untouched"]', 'fails = ["rotated-90"]', "no wrong solution fails existing-markups-untouched"),
    ],
)  # fmt: skip
def test_checks_need_known_answers_that_prove_them(copy, old, new, message):
    if message is None:
        copy("controls.toml", old, new)  # still failed by another wrong solution
    else:
        with pytest.raises(ModelLabError, match=message):
            copy("controls.toml", old, new)

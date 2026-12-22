"""Frozen inputs: the same content is the same benchmark, and any other content is not."""

import io
import json
import os
import tarfile

import pytest
from conftest import BENCHMARK_FOLDER

from modellab import ModelLabError, config, freeze

FILES = {"a.txt": b"one\n", "folder/b.bin": bytes(range(256)), "folder/deep/c.txt": "Größe".encode()}


def write(root, files):
    for name, data in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_bytes(data)
    return root


@pytest.fixture
def benchmark(copied):
    return config.load_benchmark(copied / "benchmarks" / BENCHMARK_FOLDER.name)


def test_a_hash_covers_names_and_bytes_and_nothing_else(tmp_path):
    folder = write(tmp_path / "x", FILES)
    write(folder, {"__pycache__/a.pyc": b"x", ".DS_Store": b"x", ".git/config": b"x"})
    os.utime(folder / "a.txt", (0, 0))
    assert freeze.read_tree(folder) == FILES
    expected = freeze.digest(FILES)
    assert freeze.digest(dict(reversed(FILES.items()))) == expected
    assert freeze.digest({**FILES, "a.txt": b"one\r\n"}) != expected
    assert freeze.digest({"b.txt" if name == "a.txt" else name: data for name, data in FILES.items()}) != expected


def test_names_that_clash_on_windows_are_refused(tmp_path):
    folder = write(tmp_path / "x", {"Read.me": b"1", "read.me": b"2"})
    if len(list(folder.iterdir())) == 1:
        pytest.skip("this file system cannot hold both names")
    with pytest.raises(ModelLabError, match="same file on Windows"):
        freeze.read_tree(folder)


def test_archives_are_reproducible_and_come_back_unchanged():
    data = freeze.pack({f"project/{name}": content for name, content in FILES.items()}, owner=1000)
    assert data == freeze.pack({f"project/{name}": FILES[name] for name in reversed(FILES)}, owner=1000)
    assert freeze.unpack(io.BytesIO(data)).files == FILES
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        assert {(entry.uid, entry.mtime) for entry in archive} == {(1000, freeze.FIXED_TIME)}


def test_a_workspace_full_of_traps_is_read_without_harm(monkeypatch):
    monkeypatch.setattr(freeze, "MAX_FILE_BYTES", 1000)
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:

        def add(name, data=b"x", **details):
            entry = tarfile.TarInfo(name)
            entry.size = len(data)
            for key, value in details.items():
                setattr(entry, key, value)
            archive.addfile(entry, io.BytesIO(data))

        add("project/good.py", b"fine")
        add("project/../../etc/passwd")
        add("project//etc/passwd")
        add("project/link", b"", type=tarfile.SYMTYPE, linkname="/etc/passwd")
        add("project/hard", b"", type=tarfile.LNKTYPE, linkname="project/good.py")
        add("project/pipe", b"", type=tarfile.FIFOTYPE)
        add("project/big.bin", b"x" * 1001)
        add("project/.git/config")
    buffer.seek(0)
    result = freeze.unpack(buffer)
    assert result.files == {"good.py": b"fine"}
    assert set(result.skipped.values()) == {"unusual name", "not a regular file", "1,001 bytes"}


def test_changes_and_patch():
    after = {"a.txt": b"two", "folder/b.bin": b"\xff\xfe", "new.txt": b"new\n"}
    assert freeze.changes(FILES, after) == {
        "a.txt": "modified", "folder/b.bin": "modified", "folder/deep/c.txt": "deleted", "new.txt": "added",
    }  # fmt: skip
    patch = freeze.patch(FILES, after)
    assert "--- a/a.txt\n+++ b/a.txt\n" in patch and "-one\n+two\n\\ No newline at end of file\n" in patch
    assert "Binary file folder/b.bin modified (256 to 2 bytes)" in patch
    assert "--- /dev/null\n+++ b/new.txt\n" in patch


def test_patterns():
    assert freeze.matches("src/a/b.py", ["src/**"]) and freeze.matches("a.py", ["src/**", "a.py"])
    assert not freeze.matches("src2/a.py", ["src/**"]) and not freeze.matches("src", ["src/**"])


def test_the_benchmark_in_this_repository_is_frozen():
    benchmark = config.load_benchmark(BENCHMARK_FOLDER)
    assert freeze.verify_lock(benchmark)["version"] == benchmark.version


@pytest.mark.parametrize(
    ("file", "part"),
    [
        ("prompt.md", "prompt"),
        ("fixture/sheetmark/coords.py", "fixture"),
        ("checks/cases.json", "checks"),
        ("environment/Dockerfile", "environment"),
        ("controls/reference/sheetmark/coords.py", "controls"),
    ],
)
def test_any_change_after_freezing_is_noticed(benchmark, file, part):
    path = benchmark.folder / file
    path.write_bytes(path.read_bytes() + b"\n")
    with pytest.raises(ModelLabError, match=f"Different: {part}"):
        freeze.verify_lock(benchmark)


def test_one_version_number_never_stands_for_two_benchmarks(benchmark):
    path = benchmark.folder / "prompt.md"
    path.write_bytes(path.read_bytes() + b"\n")
    with pytest.raises(ModelLabError, match="Raise the version"):
        freeze.write_lock(benchmark)
    settings = benchmark.folder / "benchmark.toml"
    settings.write_text(settings.read_text(encoding="utf-8").replace("version = 1", "version = 2"), encoding="utf-8")
    raised = config.load_benchmark(benchmark.folder)
    assert freeze.write_lock(raised)["version"] == 2
    freeze.verify_lock(raised)


def test_a_missing_or_damaged_lock_is_an_error(benchmark):
    lock = benchmark.folder / "lock.json"
    text = lock.read_text(encoding="utf-8")
    lock.write_text(text[:50], encoding="utf-8")
    with pytest.raises(ModelLabError, match="damaged"):
        freeze.verify_lock(benchmark)
    lock.write_text(json.dumps({**json.loads(text), "fingerprint": "sha256:0"}), encoding="utf-8")
    with pytest.raises(ModelLabError, match="Different: lock.json"):
        freeze.verify_lock(benchmark)
    lock.unlink()
    with pytest.raises(ModelLabError, match="has not been frozen"):
        freeze.verify_lock(benchmark)

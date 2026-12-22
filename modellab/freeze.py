"""Frozen inputs: folders as exact bytes, their hashes, and what changed between two of them.

A folder is read into a dict of relative path to content. Only names and content count. Timestamps,
owners and permissions differ between computers, so they are left out of hashes and set to fixed
values in archives. The same benchmark is therefore the same bytes on Windows, macOS and Linux.
"""

import difflib
import hashlib
import io
import json
import tarfile
from dataclasses import dataclass, field

from . import ModelLabError

IGNORED_FOLDERS = {"__pycache__", ".pytest_cache", ".git"}
IGNORED_FILES = {".DS_Store", "Thumbs.db", "desktop.ini"}
FIXED_TIME = 1767225600  # 2026-01-01T00:00:00Z

# What is kept of a workspace that an agent has filled. Anything beyond is reported as skipped.
MAX_FILE_BYTES = 20_000_000
MAX_KEPT_BYTES = 100_000_000
MAX_FILES = 5_000
MAX_SCANNED_BYTES = 2_000_000_000


def ignored(path):
    *folders, name = path.split("/")
    return name in IGNORED_FILES or not IGNORED_FOLDERS.isdisjoint(folders) or name.endswith(".pyc")


def read_tree(root):
    """Read every file under a folder that is part of a benchmark."""
    files = {}
    if not root.is_dir():
        raise ModelLabError(f"{root} is not a folder")
    for path in sorted(root.rglob("*")):
        name = path.relative_to(root).as_posix()
        if ignored(name) or path.name in IGNORED_FOLDERS:
            continue
        if path.is_symlink():
            raise ModelLabError(f"{path} is a link. A benchmark must contain the files themselves")
        if path.is_file():
            files[name] = path.read_bytes()
    folded = {}
    for name in files:
        if other := folded.get(name.casefold()):
            raise ModelLabError(f"{root}: {other} and {name} are the same file on Windows and macOS")
        folded[name.casefold()] = name
    if not files:
        raise ModelLabError(f"{root} is empty")
    return files


def sha256(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def digest(files):
    """One hash for a set of files. Changes when any name or byte changes."""
    lines = (f"{name}\0{hashlib.sha256(files[name]).hexdigest()}\n" for name in sorted(files))
    return sha256("".join(lines).encode("utf-8"))


def matches(path, patterns):
    """Whether a path is listed, either itself or through "folder/**"."""
    return any(path.startswith(pattern[:-2]) if pattern.endswith("/**") else path == pattern for pattern in patterns)


# --- Archives ----------------------------------------------------------------------------------------


def pack(files, *, owner=0, private=False):
    """Pack files into a tar whose bytes depend only on names and content.

    private leaves out read access for every user but the owner.
    """
    folders = {"/".join(name.split("/")[:depth]) for name in files for depth in range(1, name.count("/") + 1)}
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.PAX_FORMAT) as archive:
        for name in sorted(folders | set(files)):
            entry = tarfile.TarInfo(name)
            entry.uid = entry.gid = owner
            entry.mtime = FIXED_TIME
            if name in files:
                entry.size = len(files[name])
                entry.mode = 0o600 if private else 0o644
                archive.addfile(entry, io.BytesIO(files[name]))
            else:
                entry.type = tarfile.DIRTYPE
                entry.mode = 0o700 if private else 0o755
                archive.addfile(entry)
    return buffer.getvalue()


@dataclass
class Snapshot:
    """Files taken from a container. Nothing in it is trusted or written to disk under its own name."""

    files: dict = field(default_factory=dict)
    skipped: dict = field(default_factory=dict)  # path: reason


def unpack(stream):
    """Read the tar that "docker cp container:/folder -" writes, dropping the leading folder name."""
    result, kept, scanned = Snapshot(), 0, 0
    with tarfile.open(fileobj=stream, mode="r|") as archive:
        for entry in archive:
            _, _, name = entry.name.partition("/")
            scanned += entry.size
            if scanned > MAX_SCANNED_BYTES:
                result.skipped["(the rest)"] = f"the folder is over {MAX_SCANNED_BYTES // 10**9} GB"
                break
            if not name or entry.isdir() or ignored(name):
                continue
            shown = name.encode("utf-8", "surrogateescape").decode("utf-8", "replace")
            if shown != name or name.startswith("/") or ".." in name.split("/"):
                result.skipped[shown] = "unusual name"
            elif not entry.isreg():
                result.skipped[shown] = "not a regular file"
            elif entry.size > MAX_FILE_BYTES:
                result.skipped[shown] = f"{entry.size:,} bytes"
            elif len(result.files) >= MAX_FILES or kept + entry.size > MAX_KEPT_BYTES:
                result.skipped["(more)"] = "too many files"
            else:
                result.files[name] = archive.extractfile(entry).read()
                kept += entry.size
    return result


# --- Changes -----------------------------------------------------------------------------------------


def changes(before, after):
    """Return {path: "added" | "modified" | "deleted"}."""
    result = {}
    for name in sorted(before.keys() | after.keys()):
        if name not in before:
            result[name] = "added"
        elif name not in after:
            result[name] = "deleted"
        elif before[name] != after[name]:
            result[name] = "modified"
    return result


def patch(before, after):
    """A unified diff of two sets of files, for people to read."""
    parts = []
    for name, change in changes(before, after).items():
        old, new = before.get(name, b""), after.get(name, b"")
        try:
            sides = [io.StringIO(side.decode("utf-8")).readlines() for side in (old, new)]
        except UnicodeDecodeError:
            parts.append(f"Binary file {name} {change} ({len(old):,} to {len(new):,} bytes)\n")
            continue
        titles = [
            "/dev/null" if change == "added" else f"a/{name}",
            "/dev/null" if change == "deleted" else f"b/{name}",
        ]
        for line in difflib.unified_diff(*sides, *titles):
            parts.append(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n")
    return "".join(parts)


# --- The lock file -----------------------------------------------------------------------------------


def fingerprint(benchmark):
    """Hash every part of a benchmark. The overall fingerprint covers what a result depends on.

    Controls are listed but not part of the fingerprint: they test the checks and never touch a trial.
    """
    folder = benchmark.folder
    parts = {
        "benchmark.toml": sha256((folder / "benchmark.toml").read_bytes()),
        "prompt": sha256((folder / benchmark.prompt).read_bytes()),
        "fixture": digest(read_tree(folder / benchmark.fixture)),
        "environment": digest(read_tree((folder / benchmark.dockerfile).parent)),
        "checks": digest(read_tree(folder / benchmark.checks_folder)),
    }
    return {
        "benchmark": benchmark.name,
        "version": benchmark.version,
        "fingerprint": sha256(json.dumps(parts, sort_keys=True).encode()),
        "parts": parts,
        "controls": digest(read_tree(folder / "controls")),
    }


def read_lock(benchmark):
    path = benchmark.folder / "lock.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except ValueError as error:
        raise ModelLabError(f"{path} is damaged: {error}") from error


def verify_lock(benchmark):
    """Return the lock if the benchmark still is what was frozen. Otherwise say what differs."""
    locked, current = read_lock(benchmark), fingerprint(benchmark)
    command = f"python -m modellab freeze {benchmark.folder}"
    if locked is None:
        raise ModelLabError(f"{benchmark.name} has not been frozen. Run: {command}")
    if locked != current:
        differs = [name for name, value in current["parts"].items() if locked.get("parts", {}).get(name) != value]
        if locked.get("controls") != current["controls"]:
            differs.append("controls")
        raise ModelLabError(
            f"{benchmark.name} is not what was frozen as version {locked.get('version')}. "
            f"Different: {', '.join(differs) or 'lock.json'}. If that is intended, raise the version in "
            f"benchmark.toml and run: {command}"
        )
    return locked


def read_frozen(benchmark, lock):
    """Read the project, the task and the checks once, as (fixture, prompt, checks).

    A run works from these copies, so that editing a file cannot change a run that has started.
    """
    folder = benchmark.folder
    fixture, prompt = read_tree(folder / benchmark.fixture), (folder / benchmark.prompt).read_bytes()
    checks = read_tree(folder / benchmark.checks_folder)
    for part, found in (("fixture", digest(fixture)), ("prompt", sha256(prompt)), ("checks", digest(checks))):
        if found != lock["parts"][part]:
            raise ModelLabError(f"{benchmark.name} is not what was frozen. Different: {part}")
    return fixture, prompt, checks


def write_lock(benchmark):
    """Freeze a benchmark. One version number never stands for two different benchmarks."""
    locked, current = read_lock(benchmark), fingerprint(benchmark)
    if locked and locked["fingerprint"] != current["fingerprint"] and locked["version"] >= current["version"]:
        raise ModelLabError(
            f"{benchmark.name} has changed since version {locked['version']} was frozen. "
            f"Raise the version in benchmark.toml first, so that old results stay comparable"
        )
    text = json.dumps(current, indent=2) + "\n"
    (benchmark.folder / "lock.json").write_bytes(text.encode("utf-8"))
    return current

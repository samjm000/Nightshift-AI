"""Copies, moves and deletions a plan asks for, carried out by NightShift itself before the writer
starts. Writing code is the models' work; moving files around isn't, and a model that has to retype a
file to copy it, or has no tool to delete one, only spends tokens and gets it wrong."""
import shutil
from collections.abc import Callable
from pathlib import Path, PurePosixPath

from .errors import NightShiftError
from .providers.base import MAX_OPERATIONS


def checked(root: Path, name: str) -> Path:
    """A file or folder path inside the worktree: relative, no '..', no .git, no symlinks on the way."""
    path = PurePosixPath(name)
    if (not name or name != path.as_posix() or path.is_absolute() or not path.parts
            or any(part in {".", ".."} or part.lower() == ".git" for part in path.parts)
            or any(ord(char) < 32 for char in name)):
        raise NightShiftError(f"Invalid worktree path: {name!r}", "permission")
    target = root
    for part in path.parts:
        target = target / part
        if target.is_symlink():
            raise NightShiftError(f"Symlink in worktree path: {name!r}", "permission")
    return target


class View:
    """The worktree's files as they will be after the operations so far, so a plan's operations are
    all checked, in order, before any is carried out."""

    def __init__(self, root: Path, list_files: Callable[[str], list[str]]):
        self.root, self.list_files, self.changes = root, list_files, {}

    def is_file(self, name: str) -> bool:
        return self.changes[name] if name in self.changes else checked(self.root, name).is_file()

    def files_under(self, folder: str) -> list[str]:
        prefix = folder + "/"
        names = {name for name in self.list_files(folder) if checked(self.root, name).is_file()}
        names |= {name for name in self.changes if name.startswith(prefix)}
        return sorted(name for name in names if self.is_file(name))

    def exists(self, name: str) -> bool:
        return self.is_file(name) or bool(self.files_under(name))


def expand(view: View, operation: dict) -> list[tuple[str, str, str]]:
    """The operation as (action, source file, destination file) for each file it covers. A source
    that's gone but whose destination exists was already done (an earlier attempt on the step)."""
    action, source, target = operation["action"], operation["from"].strip("/"), operation.get("to", "").strip("/")
    if action not in {"copy", "move", "delete"}:
        raise NightShiftError(f"Unknown file operation {action!r}.", "protocol")
    if action != "delete" and not target:
        raise NightShiftError(f"{action} {source!r} needs a destination in 'to'.", "protocol")
    checked(view.root, source)
    if action != "delete":
        checked(view.root, target)
        if source == target:
            raise NightShiftError(f"{action} {source!r}: 'from' and 'to' are the same path.", "protocol")
    if view.is_file(source):
        files = [(action, source, target)]
    elif names := view.files_under(source):
        files = [(action, name, "" if action == "delete" else target + name[len(source):]) for name in names]
    elif action == "delete" or view.exists(target):
        return []
    else:
        raise NightShiftError(f"{action} {source!r}: there is no such file or folder.", "protocol")
    for action, source, target in files:
        if target:
            view.changes[target] = True
        if action != "copy":
            view.changes[source] = False
    return files


def apply_operations(root: Path, operations: list[dict], list_files: Callable[[str], list[str]],
                     allowed: Callable[[str], bool], done: set[str] = frozenset()) -> tuple[set[str], list[str]]:
    """Carry out the operations in order, all or none. Returns the paths they changed and the problems
    found; nothing is touched unless there are none."""
    if len(operations) > MAX_OPERATIONS:
        return set(), [f"A plan may ask for at most {MAX_OPERATIONS} file operations ({len(operations)} given)."]
    work, problems = [], []
    view = View(root, list_files)
    for number, operation in enumerate(operations, 1):
        try:
            files = expand(view, operation)
        except NightShiftError as error:
            problems.append(f"File operation {number}: {error}")
            continue
        for action, source, target in files:
            for name in (source, target):
                if name and not allowed(name):
                    problems.append(f"File operation {number}: {name!r} is a restricted path.")
            if target and checked(root, target).is_dir() and not view.changes.get(target):
                problems.append(f"File operation {number}: {target!r} is a folder, not a file.")
        work += files
    if problems:
        return set(), problems
    touched = set()
    # A journal of what's been done, with a backup of each file before it's overwritten or removed,
    # so a failure part-way can put everything back as it was (modes included).
    import tempfile
    with tempfile.TemporaryDirectory(prefix="nightshift-ops-") as scratch:
        backups: dict[str, Path] = {}
        created_files: list[Path] = []
        created_folders: list[Path] = []

        def back_up(name: str) -> None:
            path = root / name
            # A file an earlier operation here created has nothing to go back to: undoing removes it.
            if name not in backups and path.is_file() and path not in created_files:
                copy = Path(scratch) / str(len(backups))
                shutil.copy2(path, copy)
                backups[name] = copy

        try:
            for action, source, target in work:
                origin = root / source
                if action == "copy" and target in done and (root / target).is_file():
                    # Copied by an earlier attempt on the step, whose edits to the copy stand: a plan that
                    # repeats the copy keeps them rather than copying over them.
                    continue
                if action in {"copy", "move"}:
                    destination = root / target
                    missing = [folder for folder in destination.parents
                               if not folder.exists() and root in folder.parents]
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    created_folders += reversed(missing)
                    if destination.is_file():
                        back_up(target)
                    elif target not in backups:
                        created_files.append(destination)
                    # copy2 keeps the file's mode (an executable stays one), as git mv would.
                    shutil.copy2(origin, destination)
                    touched.add(target)
                if action in {"move", "delete"}:
                    back_up(source)
                    origin.unlink()
                    touched.add(source)
                    # Folders left empty go too, as they would in Git, and so do folders left holding
                    # only Python's caches: one left behind would still import, as an empty namespace package.
                    parent = origin.parent
                    while parent != root and parent.is_dir() and only_caches(parent):
                        shutil.rmtree(parent)
                        parent = parent.parent
        except OSError as error:
            for path in created_files:
                path.unlink(missing_ok=True)
            for name, copy in backups.items():
                try:
                    (root / name).parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(copy, root / name)
                except OSError:
                    pass
            for folder in reversed(created_folders):
                try:
                    folder.rmdir()
                except OSError:
                    pass
            return set(), [f"The file operations stopped part-way and were undone: {error}"]
    return touched, []


CACHE_FOLDERS = {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"}


def only_caches(folder: Path) -> bool:
    """Whether a folder holds nothing but tool caches (none of them tracked), or nothing at all."""
    return all(entry.is_dir() and not entry.is_symlink() and entry.name in CACHE_FOLDERS
               for entry in folder.iterdir())


def describe(operations: list[dict]) -> str:
    """The operations as the writer is told about them: already done, not to be redone."""
    lines = []
    for item in operations:
        if item["action"] == "delete":
            lines.append(f"- deleted {item['from']}")
        else:
            lines.append(f"- {'copied' if item['action'] == 'copy' else 'moved'} {item['from']} to {item['to']}")
    return ("NightShift has already carried out these file operations exactly, so don't redo them; the "
            "files are in place for you to edit:\n" + "\n".join(lines))

import re
import shlex
import tempfile
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

from .errors import NightShiftError
from .github_auth import credential_environment
from .managed_tools import find_github_cli
from .process import Runner, redact
from .tasks import Task

# Installed packages a worktree borrows from the project: never in Git, too big to copy.
LINKED = ("node_modules",)

# Nothing NightShift runs may stop and wait for a person: no password, passphrase or
# credential-manager prompt. A missing credential fails at once and is reported instead.
NO_PROMPTS = {
    "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never", "GIT_ASKPASS": "", "SSH_ASKPASS": "",
    "GIT_SSH_COMMAND": "ssh -o BatchMode=yes -o ConnectTimeout=20", "GH_PROMPT_DISABLED": "1",
}


def github_repository(value: str) -> tuple[str, str]:
    value = value.strip()
    try:
        if "://" in value:
            url = urlsplit(value)
            if url.scheme != "https" or url.netloc.lower() != "github.com" or url.query or url.fragment:
                raise ValueError
            value = url.path.strip("/")
        match = re.fullmatch(r"([A-Za-z0-9][A-Za-z0-9-]{0,38})/([A-Za-z0-9_.-]{1,100})", value)
        if match is None:
            raise ValueError
        owner, repository = match.groups()
        repository = repository.lower().removesuffix(".git")
        if repository in {"", ".", ".."}:
            raise ValueError
        return owner.lower(), repository.lower()
    except ValueError as exc:
        raise NightShiftError("Enter a github.com HTTPS URL or owner/repository.", "configuration") from exc


def shareable(name: str) -> bool:
    """Whether a file may be shown to a model: never secrets, keys or other tools' private folders."""
    return not any(part.startswith(".env") or part in {".git", ".ssh", ".aws", ".claude"}
                   or part.endswith((".pem", ".key", ".p12")) for part in name.lower().split("/"))


def safe_path(root: Path, name: str) -> Path:
    path = PurePosixPath(name)
    if (not name or name != path.as_posix() or path.is_absolute()
            or any(part in {".", ".."} or part.lower() == ".git" for part in path.parts)
            or not path.parts or any(ord(char) < 32 for char in name)):
        raise NightShiftError(f"Invalid worktree path: {name!r}", "permission")
    target = root
    for part in path.parts:
        target = target / part
        if target.is_symlink():
            raise NightShiftError(f"Symlink in worktree path: {name!r}", "permission")
    if target.exists() and not target.is_file():
        raise NightShiftError(f"Expected a regular file: {name!r}", "permission")
    return target


class Git:
    def __init__(self, runner: Runner, home: Path | None = None):
        self.runner = runner
        self.home = home

    def run(self, cwd: Path, *args: str, output_limit: int = 256_000) -> str:
        # useConfigOnly: macOS Git otherwise invents user@host.local, so identity checks pass and
        # unattended commits are pushed under an address that isn't the user's.
        command = ["git", "-c", "core.hooksPath=/dev/null", "-c", "user.useConfigOnly=true"]
        if args[0] in {"clone", "fetch", "push", "remote"} and (gh := find_github_cli(self.home)):
            command.extend(["-c", f"credential.https://github.com.helper=!{shlex.quote(gh)} auth git-credential"])
        result = self.runner.run(
            [*command, *args], cwd, 60,
            env=credential_environment() | NO_PROMPTS | {"LC_ALL": "C"},
            output_limit=output_limit,
        )
        if not result.ok:
            detail = "timed out" if result.timed_out else redact(result.stderr.strip() or result.stdout.strip())
            if args[0] in {"clone", "fetch", "push"} and re.search(
                r"authentication failed|terminal prompts disabled|could not read username|repository not found|403",
                detail, re.IGNORECASE,
            ):
                raise NightShiftError(f"GitHub repository access failed. Check the URL and sign in with an account "
                                      f"that can read it. {detail}", "authentication")
            raise NightShiftError(f"git {args[0]}: {detail}", "permission" if "Permission denied" in detail else "git")
        return result.stdout

    def repository(self, path: Path, branch: str) -> Path:
        if not path.is_dir():
            raise NightShiftError(f"Repository directory unavailable: {path}", "configuration")
        root = Path(self.run(path, "rev-parse", "--show-toplevel").strip()).resolve()
        if root != path.resolve():
            raise NightShiftError("Register the Git repository root.", "configuration")
        self.run(root, "check-ref-format", f"refs/heads/{branch}")
        self.base(root, branch)
        return root

    def base(self, path: Path, branch: str) -> str:
        return self.run(path, "rev-parse", "--verify", f"refs/heads/{branch}^{{commit}}").strip()

    def branch_refs(self, path: Path) -> list[str]:
        output = self.run(path, "for-each-ref", "--format=%(refname)%09%(symref)",
                          "refs/heads/", "refs/remotes/")
        if output.endswith("[output truncated]"):
            raise NightShiftError("Branch listing exceeds the supported size.", "configuration")
        return [ref for line in output.splitlines() for ref, target in [line.split("\t", 1)]
                if not target and not ref.startswith("refs/heads/nightshift/")]

    def fetch_origin(self, path: Path) -> None:
        self.run(path, "fetch", "--no-tags", "--no-recurse-submodules", "--no-write-fetch-head",
                 "origin", "+refs/heads/*:refs/remotes/origin/*")

    def connect_github(self, home: Path, value: str, *, refresh: bool = False) -> tuple[Path, str]:
        owner, repo = github_repository(value)
        checkout = home / "projects" / owner / repo
        if checkout.resolve() != checkout:
            raise NightShiftError("The GitHub checkout path must not use symlinks.", "permission")
        url = f"https://github.com/{owner}/{repo}.git"
        if checkout.exists():
            origin = self.run(checkout, "config", "--local", "--get", "remote.origin.url").strip()
            if github_repository(origin) != (owner, repo):
                raise NightShiftError("Existing checkout belongs to a different GitHub repository.", "permission")
            if refresh:
                self.fetch_origin(checkout)
        else:
            checkout.parent.mkdir(parents=True, exist_ok=True)
            self.run(checkout.parent, "clone", "--no-recurse-submodules", "--", url, str(checkout))
        if not self.run(checkout, "for-each-ref", "--count=1", "--format=%(refname)", "refs/remotes/origin/").strip():
            raise NightShiftError(f"{owner}/{repo} is empty, so there is no branch to start from. Add a first "
                                  "commit on GitHub (for example, create a README), then try again.", "configuration")
        try:
            protected = self.run(checkout, "symbolic-ref", "--short", "refs/remotes/origin/HEAD").strip()
        except NightShiftError:
            # Cloned while the repository was empty: Git never recorded GitHub's default branch. Ask again.
            self.run(checkout, "remote", "set-head", "origin", "--auto")
            protected = self.run(checkout, "symbolic-ref", "--short", "refs/remotes/origin/HEAD").strip()
        if not protected.startswith("origin/"):
            raise NightShiftError("GitHub origin has no usable default branch.", "configuration")
        branch = protected.removeprefix("origin/")
        if branch.startswith("nightshift/"):
            raise NightShiftError("The remote default branch conflicts with reserved NightShift branches.", "configuration")
        if not self.run(checkout, "for-each-ref", "--format=%(refname)", f"refs/heads/{branch}").strip():
            # A clone made while the repository was empty has no local branch yet; start it from GitHub's.
            self.run(checkout, "checkout", "-q", "-B", branch, "--track", f"origin/{branch}")
        return self.repository(checkout, branch), branch

    def resolve_base(self, path: Path, ref: str) -> str:
        if (not ref.startswith(("refs/heads/", "refs/remotes/"))
                or ref.startswith("refs/heads/nightshift/")):
            raise NightShiftError("Select a local branch or a remote-tracking branch.", "configuration")
        self.run(path, "check-ref-format", ref)
        if ref not in self.branch_refs(path):
            raise NightShiftError(f"Source branch is unavailable: {ref}", "configuration")
        return self.run(path, "rev-parse", "--verify", f"{ref}^{{commit}}").strip()

    @staticmethod
    def branch(task: Task) -> str:
        return task.branch

    def tip(self, path: Path, branch: str) -> str | None:
        ref = f"refs/heads/{branch}"
        if ref not in self.run(path, "for-each-ref", "--format=%(refname)", ref).splitlines():
            return None
        return self.base(path, branch)

    def is_ancestor(self, path: Path, ancestor: str, descendant: str) -> bool:
        try:
            self.run(path, "merge-base", "--is-ancestor", ancestor, descendant)
        except NightShiftError:
            return False
        return True

    def create(self, task: Task, path: Path) -> None:
        repo = Path(task.repository)
        # Task worktrees stay detached at the task's base so several tasks can share one
        # overnight branch; commit() advances that branch. Prune clears a half-made worktree.
        self.run(repo, "worktree", "prune")
        self.run(repo, "worktree", "add", "--detach", "--", str(path), task.base_commit)

    def guard(self, task: Task, path: Path, *, check_head: bool = True) -> None:
        if path.is_symlink() or not path.is_dir():
            raise NightShiftError("Task worktree is missing or unsafe.", "permission")
        repo = Path(task.repository)
        for cwd in (repo, path):
            if Path(self.run(cwd, "rev-parse", "--show-toplevel").strip()).resolve() != cwd:
                raise NightShiftError("Unexpected Git top-level directory.", "permission")
        common = ("rev-parse", "--path-format=absolute", "--git-common-dir")
        if self.run(repo, *common) != self.run(path, *common):
            raise NightShiftError("Worktree belongs to a different repository.", "permission")
        if self.run(path, "rev-parse", "--symbolic-full-name", "HEAD").strip() != "HEAD":
            raise NightShiftError("Worktree switched onto a branch.", "permission")
        if check_head and self.head(path) != task.base_commit:
            raise NightShiftError("Task worktree moved outside NightShift.", "permission")

    def head(self, path: Path) -> str:
        return self.run(path, "rev-parse", "HEAD").strip()

    def tracked(self, path: Path) -> list[str]:
        output = self.run(path, "ls-files", "-z")
        if output and not output.endswith("\0"):
            raise NightShiftError("Git path listing exceeds the supported size.", "configuration")
        return list(dict.fromkeys(output.split("\0")[:-1]))

    @staticmethod
    def link_dependencies(repo: Path, path: Path) -> None:
        """Point a fresh worktree at the project's installed packages, so its tests can run there.
        The link is never part of a change: status() leaves it out."""
        for name in LINKED:
            source, target = repo / name, path / name
            if source.is_dir() and not source.is_symlink() and not (target.exists() or target.is_symlink()):
                try:
                    target.symlink_to(source, target_is_directory=True)
                except OSError:
                    pass  # Windows without symlink rights: the tests show what's missing.

    def status(self, path: Path) -> list[str]:
        links = [f":(exclude,top){name}" for name in LINKED if (path / name).is_symlink()]
        output = self.run(path, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--no-renames",
                          *(["--", ".", *links] if links else []))
        if output and not output.endswith("\0"):
            raise NightShiftError("Changed path listing exceeds the supported size.", "configuration")
        return output.split("\0")[:-1]

    def files_under(self, path: Path, folder: str) -> list[str]:
        """Files in a folder of the worktree, tracked or new, leaving out what Git ignores."""
        output = self.run(path, "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--",
                          f":(literal){folder}", output_limit=16_000_000)
        if output and not output.endswith("\0"):
            raise NightShiftError(f"The listing of {folder!r} is too long to move or delete as one folder.",
                                  "protocol")
        return sorted({name for name in output.split("\0") if name and name.startswith(folder.rstrip("/") + "/")})

    def changed_paths(self, path: Path) -> set[str]:
        return {record[3:] for record in self.status(path)}

    def move_onto(self, path: Path, tip: str) -> bool:
        """Put the worktree on `tip`, carrying its uncommitted changes across. False when they don't
        apply there; the worktree is then on `tip` without them."""
        links = [f":(exclude,top){name}" for name in LINKED if (path / name).is_symlink()]
        self.run(path, "add", "-A", "--", ".", *links)
        patch = self.run(path, "diff", "--cached", "--binary", "--no-ext-diff", "--no-textconv", "HEAD",
                         output_limit=50_000_000)

        def reset() -> None:
            self.run(path, "reset", "-q", "--hard", tip)
            self.run(path, "clean", "-fdq", "--", ".", *links)

        reset()
        if not patch.strip():
            return True
        with tempfile.TemporaryDirectory(prefix="nightshift-move-") as directory:
            saved = Path(directory) / "changes.patch"
            saved.write_text(patch, encoding="utf-8")
            try:
                self.run(path, "apply", "--3way", "--index", str(saved))
            except NightShiftError:
                reset()
                return False
        return True

    def restore(self, path: Path, tree: str, name: str) -> None:
        """Put one file back as it is in `tree`, or remove it if `tree` doesn't have it."""
        target = safe_path(path, name)
        if self.run(path, "ls-tree", "--name-only", tree, "--", f":(literal){name}").strip():
            self.run(path, "checkout", tree, "--", f":(literal){name}")
        else:
            self.run(path, "rm", "-q", "--cached", "--ignore-unmatch", "--", f":(literal){name}")
            target.unlink(missing_ok=True)

    def keep_tracked(self, path: Path, names: set[str]) -> list[str]:
        """Mark files NightShift copied or moved as part of the change even where .gitignore would
        leave them out, as git mv keeps a moved file tracked. Returns the ones that needed it."""
        present = sorted(name for name in names if safe_path(path, name).is_file())
        if not present:
            return []
        # check-ignore exits 1 when nothing is ignored, so it is run directly rather than through run().
        result = self.runner.run(["git", "check-ignore", "--no-index", "--stdin", "-z"], path, 60,
                                 env=NO_PROMPTS | {"LC_ALL": "C"}, input_text="\0".join(present) + "\0")
        if result.returncode not in {0, 1}:
            raise NightShiftError("Couldn't check which moved files Git ignores: "
                                  + redact(result.stderr.strip()), "configuration")
        ignored = [name for name in result.stdout.split("\0") if name]
        if ignored:
            self.run(path, "add", "--force", "--intent-to-add", "--",
                     *(f":(literal){name}" for name in ignored))
        return ignored

    def untracked(self, path: Path) -> set[str]:
        return {record[3:] for record in self.status(path) if record.startswith("??")}

    def remove_new(self, path: Path, before: set[str]) -> list[str]:
        """Delete untracked files that appeared since `before`: what running the checks left behind,
        such as the .uid files Godot writes for new scripts, which aren't part of the change."""
        removed = sorted(self.untracked(path) - before)
        for name in removed:
            safe_path(path, name).unlink(missing_ok=True)
        return removed

    def stage(self, path: Path, allowed: set[str], *, editable: set[str] | None = None) -> str:
        records = self.status(path)
        changed = {record[3:] for record in records}
        if changed - allowed:
            raise NightShiftError(f"Changes outside planned files: {sorted(changed - allowed)}", "permission")
        for name in changed:
            safe_path(path, name)
        unstaged = sorted(record[3:] for record in records if record[1] != " ")
        if editable is not None and set(unstaged) - editable:
            raise NightShiftError("Changes outside the current checklist step's plan.", "permission")
        if unstaged:
            # --force: status lists only files Git is meant to keep, including moved files kept tracked
            # inside an ignored folder, which plain add refuses when named.
            self.run(path, "add", "-A", "--force", "--", *(f":(literal){name}" for name in unstaged))
        return self.run(path, "write-tree").strip()

    def staged_paths_since(self, path: Path, tree: str) -> set[str]:
        output = self.run(path, "diff", "--cached", "--no-ext-diff", "--no-renames",
                          "--name-only", "-z", tree, "--")
        if output and not output.endswith("\0"):
            raise NightShiftError("Staged path listing exceeds the supported size.", "configuration")
        return set(output.split("\0")[:-1])

    @staticmethod
    def message(task: Task, step: int | None = None) -> str:
        steps = task.report.get("steps", [])
        if step is not None and steps:
            title = " ".join(steps[step - 1]["description"].split())
            trailer = f"NightShift task {task.id} · step {step} of {len(steps)}"
        else:
            title = " ".join(task.description.split())
            trailer = f"NightShift task {task.id}"
        title = title if len(title) <= 72 else title[:71].rstrip() + "…"
        return f"{title}\n\n{trailer}"

    def commit(self, task: Task, path: Path, tree: str, step: int | None = None) -> str | None:
        self.guard(task, path, check_head=False)
        repo, base, branch = Path(task.repository), task.base_commit, self.branch(task)
        head, tip = self.head(path), self.tip(Path(task.repository), branch)
        message = self.message(task, step)

        def ours(commit: str) -> bool:
            return (self.run(path, "rev-list", "--parents", "-n", "1", commit).split() == [commit, base]
                    and self.run(path, "show", "-s", "--format=%B", commit).strip() == message
                    and self.run(path, "rev-parse", f"{commit}^{{tree}}").strip() == tree)

        # A crash can land between the commit and the database write; recognise our own commit.
        if head != base:
            if ours(head) and tip and self.is_ancestor(repo, head, tip):
                return head
            raise NightShiftError("Task worktree moved outside NightShift.", "permission")
        if tip and tip != base:
            if ours(tip):
                self.run(path, "update-ref", "--no-deref", "HEAD", tip, base)
                return tip
            raise NightShiftError(f"{branch} moved since this task started; requeue the task from the "
                                  f"branch's latest commit.", "permission")
        if self.run(path, "write-tree").strip() != tree:
            raise NightShiftError("Validated index changed before commit.", "permission")
        if self.run(path, "rev-parse", "HEAD^{tree}").strip() == tree:
            return None
        # Commit the validated tree, then compare-and-swap the overnight branch:
        # it must still point at this task's base, or not exist yet.
        commit = self.run(path, "commit-tree", tree, "-p", base, "-m", message).strip()
        self.run(path, "update-ref", f"refs/heads/{branch}", commit, tip or "0" * len(base))
        self.run(path, "update-ref", "--no-deref", "HEAD", commit, base)
        return commit

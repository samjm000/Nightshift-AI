from pathlib import Path
from tempfile import mkdtemp

from .config import Config, save
from .database import Database
from .git_manager import Git
from .process import Runner
from .reporting import write_ledger


def prepare_demo() -> tuple[Path, str]:
    root = Path(mkdtemp(prefix="nightshift-demo-")).resolve()
    repo, home = root / "project", root / "data"
    repo.mkdir()
    home.mkdir(mode=0o700)
    git = Git(Runner())
    git.run(repo, "init", "--quiet", "--initial-branch=main", "--template=")
    git.run(repo, "config", "--local", "user.name", "NightShift Demo")
    git.run(repo, "config", "--local", "user.email", "demo@example.invalid")
    git.run(repo, "config", "--local", "commit.gpgsign", "false")
    git.run(repo, "commit", "--quiet", "--allow-empty", "--message", "Initial demo commit")
    config = Config()
    config.project.repository = str(repo)
    config.validation.commands = [["git", "diff", "--cached", "--check"]]
    save(home / "config.yaml", config)
    db = Database(home / "queue.sqlite3")
    db.init()
    task = db.add("Try NightShift", str(repo), "main", ["Write a short note", "Add a second checklist item"])
    write_ledger(home, task)
    return home, task.id

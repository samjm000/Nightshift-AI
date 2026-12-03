import json
import shlex
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, ttk

from .config import ARCHITECT_LABELS, load
from .errors import NightShiftError
from .github_auth import DEVICE_URL, GitHubDeviceLogin, open_device_page, require_github_cli
from .login import architect_login


def branch_label(ref: str) -> str:
    if ref.startswith("refs/heads/"):
        return ref.removeprefix("refs/heads/") + "  (local)"
    return ref.removeprefix("refs/remotes/")


class SetupDialog:
    def __init__(self, desktop, title: str):
        self.desktop = desktop
        self.window = tk.Toplevel(desktop.root)
        self.window.title(title)
        self.window.transient(desktop.root)
        self.window.minsize(460, 245)
        self.window.bind("<Escape>", lambda _event: self.window.destroy())
        self.body = ttk.Frame(self.window, style="Panel.TFrame", padding=22)
        self.body.pack(fill="both", expand=True)
        self.body.columnconfigure(1, weight=1)
        ttk.Label(self.body, text=title, style="Section.TLabel").grid(
            row=0, column=0, columnspan=2, sticky="w", pady=(0, 16),
        )
        self.notice = tk.StringVar(master=self.window)
        self.window.grab_set()

    def field(self, row: int, label: str, widget) -> None:
        ttk.Label(self.body, text=label, style="Panel.TLabel").grid(
            row=row, column=0, sticky="w", padx=(0, 14), pady=5,
        )
        widget.grid(row=row, column=1, sticky="ew", pady=5)

    def message(self, row: int) -> None:
        ttk.Label(self.body, textvariable=self.notice, style="Detail.TLabel",
                  wraplength=410, justify="left").grid(
            row=row, column=0, columnspan=2, sticky="w", pady=(8, 0),
        )

    def command(self, args, progress, done, failed=None):
        def success(message):
            if self.window.winfo_exists():
                done(message)

        def failure(message):
            if self.window.winfo_exists():
                self.notice.set(message)
                if failed:
                    failed()

        return self.desktop.command(args, progress, success, notice=self.notice, failure=failure)


class ProjectSetup(SetupDialog):
    def __init__(self, desktop, config):
        super().__init__(desktop, "Connect GitHub")
        self.config = config
        self.repository = ttk.Entry(self.body)
        self.field(1, "Repository", self.repository)
        if desktop.github_slug:
            self.repository.insert(0, desktop.github_slug)
        ttk.Label(self.body, text="github.com/owner/repository or owner/repository",
                  style="Detail.TLabel").grid(row=2, column=1, sticky="w")
        actions = ttk.Frame(self.body, style="Panel.TFrame")
        actions.grid(row=3, column=1, sticky="w", pady=(7, 10))
        ttk.Button(actions, text="Find branches", command=self.inspect_github).pack(side="left")
        self.sign_in = ttk.Button(actions, text="Sign in", command=self.sign_in_github)
        self.sign_in.pack(side="left", padx=5)
        ttk.Button(actions, text="Use local clone…", command=self.inspect_local).pack(side="left")
        self.branch = ttk.Combobox(self.body, state="disabled")
        self.field(4, "Branch", self.branch)
        self.validation = ttk.Entry(self.body)
        self.field(5, "Validation command", self.validation)
        if len(config.validation.commands) == 1:
            self.validation.insert(0, shlex.join(config.validation.commands[0]))
        ttk.Label(self.body, text="Optional for mock runs. Required for real overnight runs.",
                  style="Detail.TLabel").grid(row=6, column=1, sticky="w")
        self.checkout = None
        self.refs = {}
        self.login = None
        self.code = tk.StringVar(master=self.window)
        self.device = ttk.Frame(self.body, style="Panel.TFrame")
        self.device.grid(row=7, column=0, columnspan=2, sticky="ew", pady=(6, 0))
        ttk.Label(self.device, text=f"Enter this code at {DEVICE_URL}", style="Detail.TLabel").pack(anchor="w")
        device_actions = ttk.Frame(self.device, style="Panel.TFrame")
        device_actions.pack(fill="x", pady=(4, 0))
        ttk.Entry(device_actions, textvariable=self.code, state="readonly", width=12).pack(side="left")
        ttk.Button(device_actions, text="Copy code", command=self.copy_code).pack(side="left", padx=5)
        ttk.Button(device_actions, text="Open GitHub", command=self.open_github).pack(side="left")
        ttk.Button(device_actions, text="Cancel sign-in", command=self.cancel_login).pack(side="left", padx=5)
        self.device.grid_remove()
        self.install = ttk.Button(self.body, text="Install GitHub sign-in", command=self.install_github)
        self.message(8)
        self.confirm = ttk.Button(self.body, text="Connect project", style="Primary.TButton",
                                  state="disabled", command=self.connect)
        self.confirm.grid(row=10, column=1, sticky="e", pady=(10, 0))
        self.repository.focus_set()
        self.repository.bind("<Return>", lambda _event: self.inspect_github())
        self.window.bind("<Destroy>", self.close_login, add="+")

    def sign_in_github(self) -> None:
        try:
            require_github_cli(self.desktop.home)
        except NightShiftError:
            self.notice.set("GitHub sign-in uses a one-time download of about 15 MB when GitHub CLI is missing.")
            self.install.grid(row=9, column=0, columnspan=2, sticky="w", pady=(6, 0))
            return
        self.install.grid_remove()
        self.sign_in.configure(state="disabled")
        self.verify_credentials(allow_login=True)

    def verify_credentials(self, *, allow_login: bool) -> None:
        def checked(message):
            account = json.loads(message)["account"]
            if account:
                self.sign_in.configure(state="normal")
                self.notice.set(f"Signed in as @{account}. Git credentials are ready. Select Find branches.")
            elif allow_login:
                self.start_device_login()
            else:
                self.sign_in.configure(state="normal")
                self.notice.set("GitHub CLI did not report a signed-in account. Try Sign in again.")

        def failed():
            self.sign_in.configure(state="normal")

        if not self.command(["project", "github-auth"], "Checking GitHub credentials…", checked, failed=failed):
            failed()

    def start_device_login(self) -> None:
        try:
            self.login = GitHubDeviceLogin(self.desktop.home)
        except NightShiftError as exc:
            self.notice.set(str(exc))
            self.sign_in.configure(state="normal")
            return
        self.notice.set("Requesting a one-time code from GitHub…")
        self.window.after(100, self.poll_login)

    def poll_login(self) -> None:
        login = self.login
        if login is None:
            return
        try:
            status = login.poll()
        except (NightShiftError, OSError) as exc:
            self.cancel_login()
            self.notice.set(str(exc))
            return
        if status is None:
            if login.code and self.code.get() != login.code:
                self.code.set(login.code)
                self.device.grid()
                self.notice.set("Open GitHub in your browser and enter the code above. This window will verify your sign-in.")
            self.window.after(200, self.poll_login)
            return
        self.login = None
        self.code.set("")
        self.device.grid_remove()
        if status == 0:
            self.verify_credentials(allow_login=False)
        else:
            self.sign_in.configure(state="normal")
            self.notice.set(f"GitHub sign-in failed. {login.error_detail()}")

    def copy_code(self) -> None:
        self.window.clipboard_clear()
        self.window.clipboard_append(self.code.get())
        self.notice.set("Code copied. Paste it into GitHub’s device sign-in page.")

    def open_github(self) -> None:
        try:
            opened = open_device_page()
        except OSError:
            opened = False
        if not opened:
            self.notice.set(f"Open {DEVICE_URL} in your browser and enter the code above.")

    def install_github(self) -> None:
        self.install.configure(state="disabled")

        def ready(_message):
            self.install.configure(state="normal")
            self.sign_in_github()

        def failed():
            self.install.configure(state="normal")

        if not self.command(["project", "github-install"], "Downloading and verifying GitHub CLI…", ready,
                            failed=failed):
            failed()

    def cancel_login(self) -> None:
        self.stop_device_login()
        self.code.set("")
        self.device.grid_remove()
        self.sign_in.configure(state="normal")
        self.notice.set("GitHub sign-in cancelled.")

    def stop_device_login(self) -> None:
        if self.login is not None:
            login, self.login = self.login, None
            login.cancel()

    def close_login(self, event) -> None:
        if event.widget is self.window:
            self.stop_device_login()

    def inspect_github(self) -> None:
        value = self.repository.get().strip()
        if not value:
            self.notice.set("Enter a GitHub repository URL or owner/repository.")
            return
        self.inspect(["project", "inspect", "--", value])

    def inspect_local(self) -> None:
        selected = filedialog.askdirectory(parent=self.window, title="Choose a local Git clone",
                                           initialdir=self.config.project.repository or Path.home())
        if selected:
            self.inspect(["project", "inspect", "--local", "--", selected])

    def inspect(self, args: list[str]) -> None:
        self.checkout = None
        self.branch.set("")
        self.branch.configure(state="disabled")
        self.confirm.configure(state="disabled")

        def listed(message):
            self.checkout = json.loads(message)
            refs = self.checkout["branches"]
            self.refs = {branch_label(ref): ref for ref in sorted(refs, key=lambda ref: ref.startswith("refs/heads/"))}
            values = list(self.refs)
            preferred = self.checkout["source_ref"]
            default = f"refs/remotes/origin/{self.checkout['protected_branch']}"
            if default not in refs:
                default = f"refs/heads/{self.checkout['protected_branch']}"
            self.branch.configure(values=values, state="readonly")
            self.branch.set(branch_label(preferred if preferred in refs else default))
            self.confirm.configure(state="normal")
            self.notice.set("Choose the existing branch that NightShift should start from.")
            self.branch.focus_set()

        self.command(args, "Loading branches…", listed)

    def connect(self) -> None:
        if self.checkout is None or self.branch.get() not in self.refs:
            self.notice.set("Choose a branch.")
            return
        ref = self.refs[self.branch.get()]
        options = []
        existing = self.config.validation.commands
        before = shlex.join(existing[0]) if len(existing) == 1 else ""
        after = self.validation.get().strip()
        if after != before:
            options.append(f"--test={after}")

        def connected(_message):
            self.window.destroy()
            self.desktop.read_project()
            self.desktop.status.set("Project connected.")

        self.command(["project", "add", "--protected-branch", self.checkout["protected_branch"],
                      "--source-ref", ref, *options, "--", self.checkout["repository"]],
                     "Connecting project…", connected)


class ArchitectSetup(SetupDialog):
    def __init__(self, desktop, available):
        super().__init__(desktop, "Add architect")
        self.provider = ttk.Combobox(self.body, values=available, state="readonly")
        self.provider.current(0)
        self.field(1, "Provider", self.provider)
        self.provider.bind("<<ComboboxSelected>>", self.clear_check)
        buttons = ttk.Frame(self.body, style="Panel.TFrame")
        buttons.grid(row=2, column=1, sticky="w", pady=(7, 0))
        ttk.Button(buttons, text="Sign in", command=self.sign_in).pack(side="left")
        ttk.Button(buttons, text="Test connection", command=self.check).pack(side="left", padx=6)
        self.message(3)
        self.confirm = ttk.Button(self.body, text="Add architect", style="Primary.TButton",
                                  state="disabled", command=self.finish)
        self.confirm.grid(row=4, column=1, sticky="e", pady=(14, 0))
        self.clear_check()
        self.provider.focus_set()

    def key(self) -> str:
        return next(key for key, label in ARCHITECT_LABELS.items() if label == self.provider.get())

    def clear_check(self, _event=None):
        self.checked = None
        self.confirm.configure(state="disabled")
        self.notice.set("Sign in to the provider, then test the connection.")

    def sign_in(self):
        try:
            config = load(self.desktop.config_path)
            provider = config.architect.for_provider(self.key())
            self.desktop.show_login(shlex.join(architect_login(provider, self.desktop.home)), self.notice)
        except (NightShiftError, OSError) as exc:
            self.notice.set(str(exc))

    def check(self):
        key = self.key()
        self.provider.configure(state="disabled")
        self.confirm.configure(state="disabled")

        def ready(message):
            self.checked = key
            self.notice.set(message)
            self.provider.configure(state="readonly")
            self.confirm.configure(state="normal")

        if not self.command(["architect", "check", key], "Testing the provider…", ready,
                            failed=lambda: self.provider.configure(state="readonly")):
            self.provider.configure(state="readonly")

    def finish(self):
        if self.checked != self.key():
            self.notice.set("Test this provider before adding it.")
            return
        self.desktop.add_checked_architect(self.checked, self)

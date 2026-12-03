import json
import subprocess
import tempfile
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, font, ttk

from .briefs import read_note
from .config import ARCHITECT_LABELS, load
from .database import Database
from .desktop_setup import ArchitectSetup, ProjectSetup, branch_label
from .errors import NightShiftError
from .launching import worker_command
from .login import open_login_terminal
from .process import redact
from .reporting import render_ledger, render_overnight
from .tasks import State

BACKGROUND = "#060c09"
PANEL = "#0b1710"
SURFACE = "#101f15"
BORDER = "#244331"
TEXT = "#f5fff7"
MUTED = "#a5bdad"
ACCENT = "#65f597"
SELECTED = "#1a442c"
ALERT = "#ffb796"
LABEL_TO_KEY = {label: key for key, label in ARCHITECT_LABELS.items()}


def title_from_note(filename: Path, content: str) -> str:
    for line in content.splitlines():
        if line.startswith("# "):
            return line[2:].strip() or filename.stem
        if line.strip():
            break
    return filename.stem.replace("-", " ").replace("_", " ")


class Desktop:
    def __init__(self, root: tk.Tk, home: Path):
        self.root = root
        self.home = home
        self.personal_home = home
        self.db = Database(home / "queue.sqlite3")
        self.config_path = home / "config.yaml"
        self.process = None
        self.drag_origin = None
        self.drag_changed = False
        self.rendered_ledger = None
        self.rendered_log = None
        self.github_slug = ""

        root.title("NightShift AI")
        root.geometry("1190x790")
        root.minsize(865, 655)
        root.configure(background=BACKGROUND)
        self.theme()
        self.build()
        self.read_settings()
        self.refresh_tasks()

    def theme(self) -> None:
        style = ttk.Style(self.root)
        style.theme_use("clam")
        mono = font.nametofont("TkFixedFont").actual("family")
        self.mono = mono
        style.configure(".", background=BACKGROUND, foreground=TEXT)
        style.configure("Panel.TFrame", background=PANEL)
        style.configure("Panel.TLabel", background=PANEL, foreground=TEXT)
        style.configure("Detail.TLabel", background=PANEL, foreground=MUTED)
        style.configure("Section.TLabel", background=PANEL, foreground=TEXT, font=(mono, 12, "bold"))
        style.configure("Accent.TLabel", background=PANEL, foreground=ACCENT, font=(mono, 10))
        style.configure("TButton", background=SURFACE, foreground=TEXT, padding=(11, 7),
                        bordercolor=BORDER, lightcolor=BORDER, darkcolor=BORDER)
        style.map("TButton", background=[("active", SELECTED)], foreground=[("disabled", MUTED)])
        style.configure("Primary.TButton", background=ACCENT, foreground=BACKGROUND, padding=(17, 8))
        style.map("Primary.TButton", background=[("active", "#a3ffbd"), ("disabled", BORDER)],
                  foreground=[("disabled", MUTED)])
        style.configure("TNotebook", background=BACKGROUND, borderwidth=0, tabmargins=(0, 0, 0, 0))
        style.configure("TNotebook.Tab", background=SURFACE, foreground=MUTED, padding=(16, 9))
        style.map("TNotebook.Tab", background=[("selected", PANEL)], foreground=[("selected", ACCENT)])
        style.configure("TCheckbutton", background=BACKGROUND, foreground=TEXT, indicatorcolor=BORDER, padding=6)
        style.map("TCheckbutton", indicatorcolor=[("selected", ACCENT)])
        for name in ("TEntry", "TCombobox"):
            style.configure(name, fieldbackground=BACKGROUND, foreground=TEXT, insertcolor=TEXT, arrowcolor=ACCENT,
                            bordercolor=BORDER, lightcolor=BORDER, darkcolor=BORDER, padding=6)
            style.map(name, fieldbackground=[("readonly", BACKGROUND)],
                      foreground=[("readonly", TEXT), ("disabled", MUTED)])
        self.root.option_add("*TCombobox*Listbox.background", PANEL)
        self.root.option_add("*TCombobox*Listbox.foreground", TEXT)
        self.root.option_add("*TCombobox*Listbox.selectBackground", SELECTED)
        style.configure("Treeview", background=BACKGROUND, fieldbackground=BACKGROUND, foreground=TEXT,
                        bordercolor=BORDER, lightcolor=BORDER, darkcolor=BORDER, rowheight=31)
        style.configure("Treeview.Heading", background=SURFACE, foreground=MUTED, relief="flat",
                        font=(mono, 9, "bold"))
        style.map("Treeview", background=[("selected", SELECTED)], foreground=[("selected", TEXT)])
        style.configure("Horizontal.TProgressbar", background=ACCENT, troughcolor=SURFACE,
                        bordercolor=PANEL, lightcolor=ACCENT, darkcolor=ACCENT, thickness=5)

    def build(self) -> None:
        outer = ttk.Frame(self.root, padding=(23, 15))
        outer.pack(fill="both", expand=True)
        outer.columnconfigure(0, weight=1, minsize=300)
        outer.columnconfigure(1, weight=3)
        outer.rowconfigure(1, weight=1)
        banner = tk.Canvas(outer, height=65, background=BACKGROUND, highlightthickness=0)
        banner.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 13))
        banner.bind("<Configure>", self.draw_banner)

        rail = ttk.Frame(outer)
        rail.grid(row=1, column=0, sticky="nsew", padx=(0, 11))
        rail.columnconfigure(0, weight=1)
        self.build_setup(rail)
        self.build_work(outer)

        footer = ttk.Frame(outer)
        footer.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(13, 0))
        footer.columnconfigure(0, weight=1)
        self.status = tk.StringVar(value="Ready")
        ttk.Label(footer, textvariable=self.status, wraplength=560, justify="left").grid(row=0, column=0, sticky="w")
        self.overnight = tk.BooleanVar(value=False)
        ttk.Checkbutton(footer, text="Autonomous overnight", variable=self.overnight).grid(
            row=0, column=1, sticky="e", padx=(12, 9),
        )
        ttk.Button(footer, text="Start run", style="Primary.TButton", command=self.run_queue).grid(
            row=0, column=2, sticky="e",
        )

    def draw_banner(self, event) -> None:
        canvas = event.widget
        canvas.delete("art")
        width = event.width
        for column, x in enumerate(range(max(340, width - 440), width - 9, 15)):
            rows = 1 + (column * 11) % 4
            for row in range(rows):
                symbol = str((column * 13 + row * 7) % 10)
                color = ("#11301d", "#1a4327", "#28613a", "#347c48")[row]
                canvas.create_text(x, 7 + row * 13, text=symbol, fill=color,
                                   font=(self.mono, 9), anchor="nw", tags="art")
        canvas.create_line(0, 63, width, 63, fill=BORDER, tags="art")
        canvas.create_line(0, 63, 75, 63, fill=ACCENT, width=2, tags="art")
        canvas.create_text(0, 6, text="NightShift AI", fill=TEXT, font=(self.mono, 27, "bold"),
                           anchor="nw", tags="art")

    @staticmethod
    def card(parent, row: int, title: str):
        frame = ttk.Frame(parent, style="Panel.TFrame", padding=(15, 13))
        frame.grid(row=row, column=0, sticky="ew", pady=(0, 11))
        frame.columnconfigure(0, weight=1)
        ttk.Label(frame, text=title, style="Section.TLabel").grid(row=0, column=0, sticky="w", pady=(0, 9))
        return frame

    def build_setup(self, rail) -> None:
        project = self.card(rail, 0, "Project")
        self.repository = tk.StringVar()
        self.source = tk.StringVar()
        ttk.Label(project, textvariable=self.repository, style="Panel.TLabel",
                  wraplength=275).grid(row=1, column=0, sticky="w")
        ttk.Label(project, textvariable=self.source, style="Accent.TLabel", wraplength=275).grid(
            row=2, column=0, sticky="w", pady=(4, 10),
        )
        ttk.Button(project, text="Connect GitHub", command=self.open_project).grid(row=3, column=0, sticky="ew")
        self.demo_button = ttk.Button(project, text="Try demo", command=self.toggle_demo)
        self.demo_button.grid(row=4, column=0, sticky="ew", pady=(6, 0))

        architects = self.card(rail, 1, "Architects")
        self.order = tk.Listbox(architects, height=4, width=18, exportselection=False,
                                background=BACKGROUND, foreground=TEXT, selectbackground=SELECTED,
                                selectforeground=TEXT, highlightthickness=1, highlightbackground=BORDER,
                                relief="flat", activestyle="none")
        self.order.grid(row=1, column=0, sticky="ew", pady=(0, 8))
        self.order.bind("<ButtonPress-1>", self.start_drag)
        self.order.bind("<B1-Motion>", self.move_drag)
        self.order.bind("<ButtonRelease-1>", self.end_drag)
        self.order.bind("<Alt-Up>", lambda _event: self.move_selection(-1))
        self.order.bind("<Alt-Down>", lambda _event: self.move_selection(1))
        self.order.bind("<Delete>", lambda _event: self.remove_architect())
        controls = ttk.Frame(architects, style="Panel.TFrame")
        controls.grid(row=2, column=0, sticky="ew")
        ttk.Button(controls, text="Add", command=self.open_architect).pack(side="left")
        ttk.Button(controls, text="Remove", command=self.remove_architect).pack(side="left", padx=5)

        local = self.card(rail, 2, "Local LLM")
        ttk.Label(local, text="LM Studio endpoint", style="Detail.TLabel").grid(row=1, column=0, sticky="w")
        self.endpoint = ttk.Entry(local, width=23)
        self.endpoint.grid(row=2, column=0, sticky="ew", pady=(4, 7))
        self.endpoint.bind("<KeyRelease>", self.endpoint_edited)
        self.detected = tk.StringVar()
        ttk.Label(local, textvariable=self.detected, style="Detail.TLabel", wraplength=275).grid(
            row=3, column=0, sticky="w", pady=(0, 8),
        )
        ttk.Button(local, text="Autodetect & test", command=self.detect_model).grid(row=4, column=0, sticky="ew")

    def build_work(self, outer) -> None:
        self.tabs = ttk.Notebook(outer)
        self.tabs.grid(row=1, column=1, sticky="nsew")
        tasks = ttk.Frame(self.tabs, style="Panel.TFrame", padding=15)
        log = ttk.Frame(self.tabs, style="Panel.TFrame", padding=15)
        self.tabs.add(tasks, text="Nightshift task list")
        self.tabs.add(log, text="Overnight log")
        tasks.columnconfigure(0, weight=1)
        tasks.rowconfigure(4, weight=1)
        log.columnconfigure(0, weight=1)
        log.rowconfigure(0, weight=1)
        self.log = self.text_area(log, row=0, height=10, fixed=True)
        self.tabs.bind("<<NotebookTabChanged>>", lambda _event: self.show_log())

        bar = ttk.Frame(tasks, style="Panel.TFrame")
        bar.grid(row=0, column=0, sticky="ew", pady=(0, 9))
        self.task_count = tk.StringVar(value="0 tasks")
        ttk.Label(bar, textvariable=self.task_count, style="Detail.TLabel").pack(side="left")
        ttk.Button(bar, text="Upload note…", style="Primary.TButton", command=self.upload_note).pack(side="right")
        table = ttk.Frame(tasks, style="Panel.TFrame")
        table.grid(row=1, column=0, sticky="ew")
        table.columnconfigure(0, weight=1)
        self.queue = ttk.Treeview(table, columns=("task", "source", "state"), show="headings",
                                  selectmode="browse", height=5)
        self.queue.tag_configure("completed", foreground=ACCENT)
        for state in ("blocked", "failed", "interrupted"):
            self.queue.tag_configure(state, foreground=ALERT)
        for name, label, width in (("task", "Task", 185), ("source", "Source branch", 120), ("state", "Status", 90)):
            self.queue.heading(name, text=label, anchor="w")
            self.queue.column(name, width=width, minwidth=70, stretch=name == "task")
        self.queue.grid(row=0, column=0, sticky="ew")
        scroll = ttk.Scrollbar(table, command=self.queue.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.queue.configure(yscrollcommand=scroll.set)
        self.queue.bind("<<TreeviewSelect>>", lambda _event: self.show_ledger())

        ledger_bar = ttk.Frame(tasks, style="Panel.TFrame")
        ledger_bar.grid(row=2, column=0, sticky="ew", pady=(14, 6))
        ttk.Label(ledger_bar, text="Live ledger", style="Section.TLabel").pack(side="left")
        self.progress_text = tk.StringVar()
        ttk.Label(ledger_bar, textvariable=self.progress_text, style="Accent.TLabel").pack(side="left", padx=10)
        self.retry = ttk.Button(ledger_bar, text="Retry", command=self.retry_task, state="disabled")
        self.retry.pack(side="right")
        self.progress = ttk.Progressbar(tasks, maximum=1, value=0, mode="determinate")
        self.progress.grid(row=3, column=0, sticky="ew", pady=(0, 8))
        self.ledger = self.text_area(tasks, row=4, height=9)
        self.ledger.tag_configure("heading", foreground=ACCENT, spacing1=8, font=(self.mono, 10, "bold"))
        self.ledger.tag_configure("done", foreground=ACCENT)
        self.ledger.tag_configure("detail", foreground=MUTED)

    def text_area(self, parent, *, row: int, height: int, fixed: bool = False) -> tk.Text:
        frame = ttk.Frame(parent, style="Panel.TFrame")
        frame.grid(row=row, column=0, sticky="nsew")
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(0, weight=1)
        field = tk.Text(frame, width=1, height=height, wrap="word", background=BACKGROUND, foreground=TEXT,
                        selectbackground=SELECTED, highlightthickness=1, highlightbackground=BORDER,
                        relief="flat", padx=13, pady=10, font="TkFixedFont" if fixed else "TkTextFont",
                        state="disabled")
        field.grid(row=0, column=0, sticky="nsew")
        scrollbar = ttk.Scrollbar(frame, command=field.yview)
        scrollbar.grid(row=0, column=1, sticky="ns")
        field.configure(yscrollcommand=scrollbar.set)
        return field

    def read_settings(self) -> None:
        config = load(self.config_path)
        self.read_project(config)
        self.set_order(config.architect.preferred())
        self.saved_endpoint = config.executor.base_url
        self.endpoint.delete(0, "end")
        self.endpoint.insert(0, self.saved_endpoint)
        self.model_status = config.executor.model if config.executor.provider == "aider" else "Mock demo · no model connected"
        self.detected.set(self.model_status)

    def read_project(self, config=None) -> None:
        project = (config or load(self.config_path)).project
        self.github_slug = ""
        self.source_ref = project.source_ref or (f"refs/heads/{project.protected_branch}" if project.repository else "")
        if project.repository:
            path = Path(project.repository)
            projects = self.home / "projects"
            if path.is_relative_to(projects) and len(path.relative_to(projects).parts) == 2:
                self.github_slug = path.relative_to(projects).as_posix()
            self.repository.set(self.github_slug or path.name)
            self.source.set(branch_label(self.source_ref))
        else:
            self.repository.set("No project connected")
            self.source.set("")
        if self.home != self.personal_home:
            self.repository.set("Demo workspace")
            self.demo_button.configure(text="Exit demo")
            self.demo_button.grid()
        elif not project.repository:
            self.demo_button.configure(text="Try demo")
            self.demo_button.grid()
        else:
            self.demo_button.grid_remove()

    def command(self, args, progress, success=None, *, notice=None, failure=None) -> bool:
        feedback = notice if notice is not None else self.status

        def display(message):
            try:
                feedback.set(redact(message))
            except tk.TclError:
                pass

        def failed(message):
            display(message)
            if failure:
                failure(message)

        if self.process is not None:
            display("Another NightShift command is running.")
            return False
        output = tempfile.TemporaryFile()
        try:
            command, environment = worker_command(self.home, args)
            process = subprocess.Popen(
                command, env=environment, stdin=subprocess.DEVNULL, stdout=output,
                stderr=subprocess.STDOUT, start_new_session=True,
            )
        except OSError as exc:
            output.close()
            failed(str(exc))
            return False
        self.process = process
        display(progress)

        def poll():
            result = process.poll()
            if result is None:
                self.root.after(150, poll)
                return
            self.process = None
            with output:
                output.seek(0)
                message = output.read(300_000).decode(errors="replace").strip()
            if result:
                failed(message[:700] or f"Command exited with status {result}.")
                return
            display("Ready" if success else message[:700] or "Done")
            if success:
                try:
                    success(message)
                except (NightShiftError, ValueError, OSError) as exc:
                    failed(str(exc))

        self.root.after(100, poll)
        return True

    def open_project(self) -> None:
        if self.process is not None:
            self.status.set("Wait for the current action to finish before changing projects.")
            return
        if self.home != self.personal_home:
            self.switch_home(self.personal_home)
        ProjectSetup(self, load(self.config_path))

    def switch_home(self, home: Path) -> None:
        self.home = home
        self.config_path = home / "config.yaml"
        self.db = Database(home / "queue.sqlite3")
        self.read_settings()
        self.update_task_rows()
        self.show_log()

    def toggle_demo(self) -> None:
        if self.process is not None:
            self.status.set("Wait for the current action to finish before switching workspaces.")
            return
        if self.home != self.personal_home:
            self.switch_home(self.personal_home)
            self.status.set("Returned to your NightShift workspace.")
            return

        def ready(message):
            demo = json.loads(message)
            self.switch_home(Path(demo["home"]))
            self.tabs.select(0)
            self.queue.selection_set(demo["task_id"])
            self.show_ledger()
            self.status.set("Demo ready. Select Start run to watch the two checklist steps and commit.")

        self.command(["demo"], "Preparing a disposable demo…", ready)

    def open_architect(self) -> None:
        current = set(self.current_order())
        available = [label for key, label in ARCHITECT_LABELS.items() if key != "mock" and key not in current]
        if available:
            ArchitectSetup(self, available)
        else:
            self.status.set("All supported architects are already in the list.")

    def show_login(self, command: str, notice) -> None:
        self.root.clipboard_clear()
        self.root.clipboard_append(command)
        try:
            opened = open_login_terminal(command)
        except OSError:
            opened = False
        if opened:
            notice.set("Finish sign-in in the terminal. The command is also on your clipboard.")
        else:
            notice.set("Sign-in command copied. Paste it into your terminal to continue.")

    def current_order(self) -> list[str]:
        return [LABEL_TO_KEY[label] for label in self.order.get(0, "end")]

    def set_order(self, keys: list[str]) -> None:
        self.saved_order = keys
        self.order.delete(0, "end")
        for key in keys:
            self.order.insert("end", ARCHITECT_LABELS[key])

    def add_checked_architect(self, key: str, dialog) -> None:
        order = [item for item in self.current_order() if item != "mock"]
        if key not in order:
            order.append(key)

        def added(_message):
            self.set_order(order)
            self.status.set(f"{ARCHITECT_LABELS[key]} added.")
            dialog.window.destroy()

        dialog.command(["architect", "queue", *order], "Adding architect…", added)

    def remove_architect(self) -> None:
        if not (selection := self.order.curselection()):
            return
        order = self.current_order()
        order.pop(selection[0])
        self.save_order(order or ["mock"])

    def save_order(self, keys: list[str]) -> None:
        if keys == self.saved_order:
            return
        started = self.command(
            ["architect", "queue", *keys], "Saving architect order…", lambda _message: self.set_order(keys),
            failure=lambda _message: self.set_order(self.saved_order),
        )
        if not started:
            self.set_order(self.saved_order)

    def start_drag(self, event) -> str:
        self.drag_origin = self.order.nearest(event.y)
        self.drag_changed = False
        self.select_architect(self.drag_origin)
        return "break"

    def move_drag(self, event) -> str:
        if self.drag_origin is not None:
            target = self.order.nearest(event.y)
            if self.move_architect(self.drag_origin, target):
                self.drag_changed = True
                self.drag_origin = target
        return "break"

    def end_drag(self, _event) -> str:
        if self.drag_changed:
            self.save_order(self.current_order())
        self.drag_origin = None
        self.drag_changed = False
        return "break"

    def select_architect(self, index: int) -> None:
        self.order.focus_set()
        self.order.selection_clear(0, "end")
        self.order.select_set(index)
        self.order.activate(index)

    def move_architect(self, origin: int, target: int) -> bool:
        if origin == target or not 0 <= target < self.order.size():
            return False
        name = self.order.get(origin)
        self.order.delete(origin)
        self.order.insert(target, name)
        self.select_architect(target)
        return True

    def move_selection(self, shift: int) -> str:
        selection = self.order.curselection()
        if selection and self.move_architect(selection[0], selection[0] + shift):
            self.save_order(self.current_order())
        return "break"

    def endpoint_edited(self, _event=None) -> None:
        if self.endpoint.get().strip() != self.saved_endpoint:
            self.detected.set("Test this endpoint before running.")
        else:
            self.detected.set(self.model_status)

    def detect_model(self) -> None:
        endpoint = self.endpoint.get().strip()
        if not endpoint:
            self.status.set("Enter the LM Studio endpoint.")
            return

        def detected(message):
            model = json.loads(message)["model"]
            self.saved_endpoint = endpoint
            self.model_status = f"Connected · {model}"
            self.endpoint_edited()
            self.status.set("LM Studio returned a chat response.")

        self.command(["local", "detect", f"--url={endpoint}"], "Detecting the loaded LM Studio model…", detected)

    def upload_note(self) -> None:
        if not self.source_ref:
            self.status.set("Connect a GitHub project and choose a branch first.")
            return
        name = filedialog.askopenfilename(parent=self.root, title="Upload task note",
                                           filetypes=[("Text and Markdown", "*.txt *.md *.markdown")])
        if not name:
            return
        try:
            path = Path(name)
            note = read_note(path)
            if not note:
                raise NightShiftError("The note is empty.")
        except (NightShiftError, OSError) as exc:
            self.status.set(redact(str(exc)))
            return

        def added(task_id):
            self.update_task_rows()
            self.queue.selection_set(task_id)
            self.queue.see(task_id)
            self.show_ledger()
            self.status.set(f"Queued {title_from_note(path, note)}.")

        self.command(["task", "add", "--base-ref", self.source_ref,
                      f"--brief={note}", "--", title_from_note(path, note)], "Importing task note…", added)

    def run_queue(self) -> None:
        if self.endpoint.get().strip() != self.saved_endpoint:
            self.status.set("Autodetect and test the new endpoint before starting.")
            return
        config = load(self.config_path)
        if config.executor.provider == "aider" and self.current_order() == ["mock"]:
            self.status.set("Add an architect before using the connected LM Studio model.")
            return
        overnight = self.overnight.get()
        self.command(["run", "--overnight" if overnight else "--once"],
                     "Starting unattended batch…" if overnight else "Running next task…")

    def retry_task(self) -> None:
        if selected := self.queue.selection():
            self.command(["task", "retry", selected[0]], "Requeueing task…")

    def refresh_tasks(self) -> None:
        self.update_task_rows()
        self.show_log()
        self.root.after(1000, self.refresh_tasks)

    def update_task_rows(self) -> None:
        rows = {row["id"]: row for row in self.db.queue_rows()}
        for existing in self.queue.get_children():
            if existing not in rows:
                self.queue.delete(existing)
        for task_id, row in rows.items():
            source = row["base_ref"] or f"refs/heads/{row['protected_branch']}"
            values = (redact(row["description"].splitlines()[0]), source.split("/", 2)[-1], row["status"])
            if not self.queue.exists(task_id):
                self.queue.insert("", "end", iid=task_id, values=values, tags=(row["status"],))
            elif tuple(self.queue.item(task_id, "values")) != values:
                self.queue.item(task_id, values=values, tags=(row["status"],))
        count = len(rows)
        self.task_count.set(f"{count} {'task' if count == 1 else 'tasks'}")
        if count and not self.queue.selection():
            self.queue.selection_set(next(iter(rows)))
        self.show_ledger()

    def show_ledger(self) -> None:
        selected = self.queue.selection()
        task = self.db.get(selected[0]) if selected else None
        self.retry.configure(state="normal" if task and task.status in {State.BLOCKED, State.INTERRUPTED}
                             else "disabled")
        steps = task.report.get("steps", []) if task else []
        completed = sum(bool(step.get("completed_at")) for step in steps)
        self.progress.configure(maximum=len(steps) or 1,
                                value=completed if steps else int(task is not None and task.status == State.COMPLETED))
        self.progress_text.set(f"{completed} / {len(steps)} steps" if steps else "")
        content = render_ledger(task) if task else "Upload a note to add your first task."
        if self.rendered_ledger == content:
            return
        self.rendered_ledger = content
        offset = self.ledger.yview()[0]
        self.ledger.configure(state="normal")
        self.ledger.delete("1.0", "end")
        for line in content.splitlines():
            if line.startswith("#"):
                self.ledger.insert("end", line.lstrip("# ") + "\n", "heading")
            elif line.startswith("- [x] "):
                self.ledger.insert("end", "✓  " + line[6:] + "\n", "done")
            elif line.startswith("- [ ] "):
                self.ledger.insert("end", "○  " + line[6:] + "\n")
            elif line.startswith(("Source:", "Updated", "Run time:", "Base revision:")):
                self.ledger.insert("end", line + "\n", "detail")
            else:
                self.ledger.insert("end", line + "\n")
        self.ledger.configure(state="disabled")
        self.ledger.yview_moveto(offset)

    def show_log(self) -> None:
        if self.tabs.index("current") != 1:
            return
        content = render_overnight(self.home, self.db.recent())
        if content == self.rendered_log:
            return
        self.rendered_log = content
        offset = self.log.yview()[0]
        self.log.configure(state="normal")
        self.log.delete("1.0", "end")
        self.log.insert("1.0", content)
        self.log.configure(state="disabled")
        self.log.yview_moveto(offset)


def launch(home: Path) -> int:
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        raise NightShiftError("Desktop mode requires an active graphical session.", "dependency") from exc
    Desktop(root, home)
    root.mainloop()
    return 0

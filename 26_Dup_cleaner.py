from __future__ import annotations

import hashlib
import os
import queue
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from tkinter import filedialog as fd
from tkinter import messagebox as mb
from tkinter import scrolledtext
from tkinter import ttk
from typing import Callable, Dict, Iterable, List, Optional

import tkinter as tk

# ----------------------------
# Config
# ----------------------------
APP_TITLE = "Duplicate & Empty File Cleaner"
APP_SIZE = "1000x760"
HASH_BUFSIZE = 1 << 20  # 1 MiB

SCOPE_OPTIONS = [
    ("only_root", "Only selected folder"),
    ("pick_subs", "Pick subfolders…"),
    ("all_subs", "All immediate subfolders"),
]
SCOPE_LABELS = {k: v for k, v in SCOPE_OPTIONS}
SCOPE_BY_LABEL = {v: k for k, v in SCOPE_OPTIONS}

LOG_DELAY_MS = 60


def format_duration(seconds: float) -> str:
    m, s = divmod(seconds, 60)
    h, m = divmod(int(m), 60)
    if h:
        return f"{h:d}:{m:02d}:{s:06.3f}"
    return f"{m:d}:{s:06.3f}"


def human_bytes(n: int) -> str:
    try:
        n = int(n)
    except Exception:
        return "0 B"
    units = ["B", "KB", "MB", "GB", "TB", "PB"]
    i = 0
    x = float(n)
    while x >= 1024.0 and i < len(units) - 1:
        x /= 1024.0
        i += 1
    if i == 0:
        return f"{int(x)} {units[i]}"
    return f"{x:.2f} {units[i]}"


class Tooltip:
    """Simple tooltip that shows dynamic text while hovering over a widget."""

    def __init__(self, widget: tk.Widget, text_fn: Callable[[], str]):
        self.widget = widget
        self.text_fn = text_fn
        self.tip: Optional[tk.Toplevel] = None
        widget.bind("<Enter>", self._show, add="+")
        widget.bind("<Leave>", self._hide, add="+")
        widget.bind("<ButtonPress>", self._hide, add="+")

    def _show(self, _evt=None):
        if self.tip is not None:
            return
        text = self.text_fn() or ""
        if not text.strip():
            return
        self.tip = tk.Toplevel(self.widget)
        self.tip.wm_overrideredirect(True)
        try:
            self.tip.attributes("-topmost", True)
        except Exception:
            pass
        lbl = ttk.Label(self.tip, text=text, relief="solid", borderwidth=1)
        lbl.configure(background="#ffffe0")
        lbl.pack(ipadx=6, ipady=4)
        x = self.widget.winfo_rootx() + 10
        y = self.widget.winfo_rooty() + self.widget.winfo_height() + 8
        self.tip.wm_geometry(f"+{x}+{y}")

    def _hide(self, _evt=None):
        if self.tip is not None:
            try:
                self.tip.destroy()
            except Exception:
                pass
            self.tip = None


# ----------------------------
# Helpers (logic)
# ----------------------------
class Cancelled(Exception):
    pass


def sha256_of(path: Path, *, bufsize: int = HASH_BUFSIZE, check_cancel: Optional[Callable[[], bool]] = None) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            if check_cancel and check_cancel():
                raise Cancelled()
            chunk = f.read(bufsize)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def count_files(dirs: Iterable[Path], *, recursive: bool = False, check_cancel: Optional[Callable[[], bool]] = None) -> int:
    total = 0
    for d in dirs:
        if recursive:
            for _dirpath, _dirnames, filenames in os.walk(d):
                if check_cancel and check_cancel():
                    raise Cancelled()
                total += len(filenames)
        else:
            for entry in d.iterdir():
                if check_cancel and check_cancel():
                    raise Cancelled()
                if entry.is_file():
                    total += 1
    return total


@dataclass
class ScanResult:
    root: Path
    allowed_dirs: List[Path]
    files_total: int
    empty_files: List[Path]
    dup_map: Dict[str, List[Path]]  # hash -> [all paths with this hash]

    @property
    def duplicate_groups(self) -> int:
        return sum(1 for paths in self.dup_map.values() if len(paths) > 1)

    @property
    def duplicate_files_to_delete(self) -> List[Path]:
        to_delete: List[Path] = []
        for paths in self.dup_map.values():
            if len(paths) > 1:
                to_delete.extend(paths[1:])
        return to_delete


# ----------------------------
# Worker
# ----------------------------
class CleanerWorker:
    def __init__(
        self,
        *,
        root: Path,
        allowed_dirs: List[Path],
        dry_run: bool,
        log: Callable[[str], None],
        progress: Callable[[int, Optional[int]], None],
        on_scan_done: Callable[[ScanResult], None],
        on_delete_done: Callable[[int, int], None],
        on_phase: Callable[[str], None],
    ) -> None:
        self.root = root
        self.allowed_dirs = allowed_dirs
        self.dry_run = dry_run
        self.log = log
        self.progress = progress
        self.on_scan_done = on_scan_done
        self.on_delete_done = on_delete_done
        self.on_phase = on_phase
        self.recursive: bool = False
        self._cancel = threading.Event()
        self._dryrun_header_printed: bool = False
        self._thread: Optional[threading.Thread] = None

    def start_scan(self) -> None:
        self._thread = threading.Thread(target=self._scan_thread, daemon=True)
        self._thread.start()

    def start_delete(self, result: ScanResult) -> None:
        self._thread = threading.Thread(target=self._delete_thread, args=(result,), daemon=True)
        self._thread.start()

    def cancel(self) -> None:
        self._cancel.set()

    def is_running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def _check_cancel(self) -> bool:
        return self._cancel.is_set()

    def _iter_files(self):
        for base in self.allowed_dirs:
            if self.recursive:
                for dirpath, _subdirs, files in os.walk(base):
                    if self._check_cancel():
                        raise Cancelled()
                    for fn in files:
                        if self._check_cancel():
                            raise Cancelled()
                        yield Path(dirpath) / fn
            else:
                for entry in base.iterdir():
                    if self._check_cancel():
                        raise Cancelled()
                    if entry.is_file():
                        yield entry

    def _scan_thread(self) -> None:
        try:
            self.on_phase("Counting files…")
            self.log(f"Scanning… Root: {self.root}")
            total_files = count_files(self.allowed_dirs, recursive=self.recursive, check_cancel=self._check_cancel)
            self.progress(0, total_files)

            self.on_phase("Scanning files…")
            empty_files: List[Path] = []
            dup_map: Dict[str, List[Path]] = {}
            processed = 0

            for entry in self._iter_files():
                if self._check_cancel():
                    raise Cancelled()
                try:
                    if not entry.is_file():
                        continue
                    st = entry.stat()
                    if st.st_size == 0:
                        empty_files.append(entry)
                    else:
                        digest = sha256_of(entry, check_cancel=self._check_cancel)
                        dup_map.setdefault(digest, []).append(entry)
                except PermissionError:
                    self.log(f"[WARN] Permission denied: {entry}")
                except FileNotFoundError:
                    self.log(f"[WARN] File disappeared during scan: {entry}")
                except Cancelled:
                    raise
                except Exception as ex:
                    self.log(f"[WARN] Failed to hash {entry}: {ex}")
                finally:
                    processed += 1
                    self.progress(processed, None)

            result = ScanResult(
                root=self.root,
                allowed_dirs=self.allowed_dirs,
                files_total=total_files,
                empty_files=empty_files,
                dup_map=dup_map,
            )
            self.on_scan_done(result)
        except Cancelled:
            self.log("Scan cancelled.")
            self.on_scan_done(ScanResult(self.root, self.allowed_dirs, 0, [], {}))
        except Exception as ex:
            self.log(f"[ERROR] Scan failed: {ex}")
            self.on_scan_done(ScanResult(self.root, self.allowed_dirs, 0, [], {}))

    def _delete_thread(self, result: ScanResult) -> None:
        try:
            self.on_phase("Deleting…")
            to_delete = result.duplicate_files_to_delete + result.empty_files
            dup_set = set(result.duplicate_files_to_delete)
            empty_set = set(result.empty_files)
            if not to_delete:
                self.on_delete_done(0, 0)
                return

            deleted = 0
            errors = 0
            processed = 0
            self.progress(0, len(to_delete))

            for p in to_delete:
                if self._check_cancel():
                    raise Cancelled()
                try:
                    _ = "duplicate file" if p in dup_set else "empty file" if p in empty_set else "file"
                    if self.dry_run:
                        if not self._dryrun_header_printed:
                            self.log("[DRY RUN] Would delete the following files:")
                            self._dryrun_header_printed = True
                        self.log(str(p))
                        deleted += 1
                    else:
                        p.unlink()
                        self.log(f"Deleted: {p}")
                        deleted += 1
                except FileNotFoundError:
                    self.log(f"[WARN] Already gone: {p}")
                except PermissionError:
                    self.log(f"[WARN] Permission denied: {p}")
                    errors += 1
                except Exception as ex:
                    self.log(f"[WARN] Failed to delete {p}: {ex}")
                    errors += 1
                finally:
                    processed += 1
                    self.progress(processed, None)

            self.on_delete_done(deleted, errors)
        except Cancelled:
            self.log("Deletion cancelled.")
            self.on_delete_done(0, 0)
        except Exception as ex:
            self.log(f"[ERROR] Deletion failed: {ex}")
            self.on_delete_done(0, 1)


# ----------------------------
# UI
# ----------------------------
class App(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title(APP_TITLE)
        self.geometry(APP_SIZE)
        self.minsize(900, 620)
        self._configure_style()

        self.dry_run = tk.BooleanVar(value=True)
        self.scope = tk.StringVar(value="only_root")
        self.folder = tk.StringVar(value="")
        self.recursive = tk.BooleanVar(value=False)

        self._selected_subfolders: List[Path] = []
        self._log_queue: "queue.Queue[str]" = queue.Queue()
        self._worker: Optional[CleanerWorker] = None
        self._last_result: Optional[ScanResult] = None

        self._log_delay_ms: int = LOG_DELAY_MS
        self._job_start_perf: Optional[float] = None
        self._phase_text = tk.StringVar(value="Idle")

        self._build_menu()
        self._build_header()
        self._build_controls()
        self._build_log_area()
        self._build_status_bar()

        self.folder.trace_add("write", lambda *_: self._refresh_action_states())

        self.after(80, self._drain_log_queue)
        self._refresh_action_states()

        self.bind_all("<Control-o>", lambda _e: self._on_browse())
        self.bind_all("<Control-r>", lambda _e: self._on_scan())
        self.bind_all("<Control-l>", lambda _e: self._clear_log())
        self.bind_all("<Control-s>", lambda _e: self._export_log())
        self.bind_all("<Escape>", lambda _e: self._on_stop())

    def _configure_style(self) -> None:
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("TButton", padding=(10, 6))
        style.configure("Accent.TButton", padding=(12, 8), font=("Segoe UI", 10, "bold"))
        style.configure("Header.TLabel", font=("Segoe UI", 18, "bold"))
        style.configure("Subtle.TLabel", foreground="#555")
        style.configure("Danger.TLabel", foreground="#b91c1c", font=("Segoe UI", 10, "bold"))
        style.configure("Ok.TLabel", foreground="#065f46", font=("Segoe UI", 10, "bold"))

    def _build_menu(self) -> None:
        m = tk.Menu(self)
        self.config(menu=m)

        filem = tk.Menu(m, tearoff=0)
        filem.add_command(label="Browse…\tCtrl+O", command=self._on_browse)
        filem.add_command(label="Export Log…\tCtrl+S", command=self._export_log)
        filem.add_separator()
        filem.add_command(label="Exit", command=self.destroy)
        m.add_cascade(label="File", menu=filem)

        act = tk.Menu(m, tearoff=0)
        act.add_command(label="Scan\tCtrl+R", command=self._on_scan)
        act.add_command(label="Stop\tEsc", command=self._on_stop)
        m.add_cascade(label="Actions", menu=act)

        view = tk.Menu(m, tearoff=0)
        view.add_command(label="Details…", command=self._show_details)
        view.add_command(label="Clear Log\tCtrl+L", command=self._clear_log)
        m.add_cascade(label="View", menu=view)

        helpm = tk.Menu(m, tearoff=0)
        helpm.add_command(label="About", command=self._about)
        m.add_cascade(label="Help", menu=helpm)

    def _about(self) -> None:
        mb.showinfo(
            "About",
            f"{APP_TITLE}\n\n"
            "• Scan for duplicate files (SHA-256)\n"
            "• Find empty (0-byte) files\n"
            "• Dry run or delete mode\n\n"
            "Tips:\n"
            "• Use Recursive to include all nested subfolders\n"
            "• In Delete mode, review Details before confirming",
        )

    def _build_header(self) -> None:
        top = ttk.Frame(self)
        top.pack(fill="x", padx=16, pady=(16, 8))

        lbl = ttk.Label(top, text=APP_TITLE, style="Header.TLabel")
        lbl.pack(side="left")

        self._mode_badge = ttk.Label(top, text="[DRY RUN]", style="Danger.TLabel")
        self._mode_badge.pack(side="left", padx=(10, 0))

        self._hint = ttk.Label(top, text=self._scan_hint_text(), style="Subtle.TLabel")
        self._hint.pack(side="right")

    def _build_controls(self) -> None:
        box = ttk.Frame(self)
        box.pack(fill="x", padx=16, pady=8)

        row1 = ttk.Frame(box)
        row1.pack(fill="x", pady=6)
        ttk.Label(row1, text="Folder:").pack(side="left")
        entry = ttk.Entry(row1, textvariable=self.folder)
        entry.pack(side="left", fill="x", expand=True, padx=8)
        ttk.Button(row1, text="Browse…", command=self._on_browse).pack(side="left")

        row2 = ttk.Frame(box)
        row2.pack(fill="x", pady=6)

        mode = ttk.Labelframe(row2, text="Run Mode")
        mode.pack(side="left", padx=(0, 12))
        ttk.Radiobutton(mode, text="Dry Run (no changes)", variable=self.dry_run, value=True, command=self._on_mode_toggle).pack(
            anchor="w", padx=8, pady=4
        )
        ttk.Radiobutton(mode, text="Delete Files (apply changes)", variable=self.dry_run, value=False, command=self._on_mode_toggle).pack(
            anchor="w", padx=8, pady=(0, 8)
        )

        scope_box = ttk.Frame(row2)
        scope_box.pack(side="left", padx=(0, 12), fill="x")
        ttk.Label(scope_box, text="Scope:").pack(side="left", padx=(0, 6))
        self._scope_combo = ttk.Combobox(scope_box, state="readonly", width=28, values=[label for _, label in SCOPE_OPTIONS])
        self._scope_combo.pack(side="left")
        self._scope_combo.bind("<<ComboboxSelected>>", self._on_scope_combo)
        self._pick_btn = ttk.Button(scope_box, text="Choose…", command=self._open_subselector, state="disabled")
        self._pick_btn.pack(side="left", padx=6)
        self._show_selected_btn = ttk.Button(scope_box, text="Selected", command=self._show_selected, state="disabled")
        self._show_selected_btn.pack(side="left", padx=(6, 0))
        self._clear_subs_btn = ttk.Button(scope_box, text="Clear", command=self._clear_subselection, state="disabled")
        self._clear_subs_btn.pack(side="left", padx=(6, 0))

        self._recurse_chk = ttk.Checkbutton(row2, text="Recursive", variable=self.recursive, command=self._on_recursive_toggle)
        self._recurse_chk.pack(side="left", padx=(8, 0))
        Tooltip(self._recurse_chk, lambda: "Includes all nested subfolders.\nWhen enabled, Scope becomes irrelevant.")

        self._scope_combo.set(SCOPE_LABELS[self.scope.get()])
        self._on_scope_changed()

        row3 = ttk.Frame(box)
        row3.pack(fill="x", pady=(6, 0))
        self._scan_btn = ttk.Button(row3, text="Scan", style="Accent.TButton", command=self._on_scan)
        self._scan_btn.pack(side="left")
        self._stop_btn = ttk.Button(row3, text="Stop", command=self._on_stop, state="disabled")
        self._stop_btn.pack(side="left", padx=(8, 0))
        ttk.Button(row3, text="Clear Log", command=self._clear_log).pack(side="left", padx=8)
        self._details_btn = ttk.Button(row3, text="Details…", command=self._show_details, state="disabled")
        self._details_btn.pack(side="left", padx=8)
        ttk.Button(row3, text="Export Log", command=self._export_log).pack(side="left")
        ttk.Button(row3, text="Open Folder", command=self._open_folder).pack(side="left", padx=8)
        ttk.Button(row3, text="Exit", command=self.destroy).pack(side="right")

    def _build_log_area(self) -> None:
        mid = ttk.Frame(self)
        mid.pack(fill="both", expand=True, padx=16, pady=8)

        self._log = scrolledtext.ScrolledText(mid, height=24, font=("Consolas", 10))
        self._log.pack(fill="both", expand=True)
        self._log.configure(state="disabled", wrap="none")

        self._log.tag_config("WARN", foreground="#b45309")
        self._log.tag_config("ERROR", foreground="#b91c1c")
        self._log.tag_config("DRY", foreground="#374151")
        self._log.tag_config("OK", foreground="#065f46")

    def _build_status_bar(self) -> None:
        bar = ttk.Frame(self)
        bar.pack(fill="x", padx=16, pady=(0, 12))

        self._progress = ttk.Progressbar(bar, mode="determinate")
        self._progress.pack(fill="x", side="left", expand=True)

        right = ttk.Frame(bar)
        right.pack(side="left")

        self._phase = ttk.Label(right, textvariable=self._phase_text, padding=(10, 0), style="Subtle.TLabel")
        self._phase.pack(side="left")

        self._status = ttk.Label(right, text="Idle", padding=(10, 0))
        self._status.pack(side="left")

    # ---------- UI callbacks ----------
    def _refresh_action_states(self) -> None:
        has_folder = bool(self.folder.get().strip())
        running = bool(self._worker and self._worker.is_running())
        self._scan_btn.configure(state=("normal" if (has_folder and not running) else "disabled"))
        self._stop_btn.configure(state=("normal" if running else "disabled"))

    def _on_browse(self) -> None:
        folder = fd.askdirectory(title="Select a folder to scan", mustexist=True)
        if folder:
            self.folder.set(folder)
        self._refresh_action_states()

    def _open_folder(self) -> None:
        p = self.folder.get().strip()
        if not p:
            mb.showinfo("Open folder", "Choose a folder first.")
            return
        try:
            path = Path(p)
            if not path.exists():
                mb.showerror("Open folder", "Folder does not exist.")
                return
            if os.name == "nt":
                os.startfile(str(path))  # type: ignore[attr-defined]
            elif os.name == "posix":
                os.system(f'open "{path}"' if "darwin" in os.sys.platform else f'xdg-open "{path}"')
            else:
                mb.showinfo("Open folder", f"Folder path:\n{path}")
        except Exception as ex:
            mb.showerror("Open folder", str(ex))

    def _on_mode_toggle(self) -> None:
        if self.dry_run.get():
            self._mode_badge.configure(text="[DRY RUN]", style="Danger.TLabel")
        else:
            self._mode_badge.configure(text="[DELETE]", style="Ok.TLabel")
        self._hint.configure(text=self._scan_hint_text())

    def _scan_hint_text(self) -> str:
        return "Recursive scan (all nested subfolders)." if self.recursive.get() else "Immediate files only (non-recursive)."

    def _on_recursive_toggle(self) -> None:
        self._hint.configure(text=self._scan_hint_text())
        self._on_scope_changed()

    def _on_scope_changed(self) -> None:
        rec = bool(self.recursive.get())
        # If recursive, scope controls are irrelevant; keep visible but disabled to reduce confusion
        scope_controls_enabled = not rec

        self._scope_combo.configure(state=("readonly" if scope_controls_enabled else "disabled"))
        self._pick_btn.configure(state=("normal" if (self.scope.get() == "pick_subs" and scope_controls_enabled) else "disabled"))

        allow_clear = self.scope.get() == "pick_subs" and bool(self._selected_subfolders) and scope_controls_enabled
        self._clear_subs_btn.configure(state=("normal" if allow_clear else "disabled"))
        self._show_selected_btn.configure(state=("normal" if allow_clear else "disabled"))

    def _on_scope_combo(self, _event=None) -> None:
        label = self._scope_combo.get()
        key = SCOPE_BY_LABEL.get(label, "only_root")
        self.scope.set(key)
        self._on_scope_changed()

    def _open_subselector(self) -> None:
        root_path = Path(self.folder.get())
        if not root_path.exists() or not root_path.is_dir():
            mb.showwarning("Select folder", "Please choose a valid folder first.")
            return
        dlg = SubfolderSelector(self, root_path, preselected=self._selected_subfolders)
        self.wait_window(dlg)
        if dlg.result is not None:
            self._selected_subfolders = dlg.result
            self._on_scope_changed()

    def _set_phase(self, text: str) -> None:
        self.after(0, lambda: self._phase_text.set(text))

    def _on_scan(self) -> None:
        if self._worker and self._worker.is_running():
            mb.showinfo("In progress", "A scan is already running. Click Stop to cancel it.")
            return
        try:
            root_path = Path(self.folder.get())
            if not root_path.exists() or not root_path.is_dir():
                mb.showerror("Invalid folder", "Please select a valid folder to scan.")
                return

            allowed_dirs: List[Path] = []
            if not self.recursive.get():
                if self.scope.get() == "all_subs":
                    allowed_dirs.extend([p for p in sorted(root_path.iterdir()) if p.is_dir()])
                elif self.scope.get() == "pick_subs":
                    if not self._selected_subfolders:
                        if not mb.askyesno("No subfolders selected", "No subfolders chosen. Scan only the selected folder?"):
                            return
                    else:
                        allowed_dirs.extend(self._selected_subfolders)

            allowed_dirs.append(root_path)

            self._job_start_perf = time.perf_counter()
            self._set_running(True)
            self._start_indeterminate("Counting files…")
            self._log_banner()

            self._worker = CleanerWorker(
                root=root_path,
                allowed_dirs=allowed_dirs,
                dry_run=self.dry_run.get(),
                log=self._enqueue_log,
                progress=self._set_progress,
                on_scan_done=self._on_scan_done_mainthread,
                on_delete_done=self._on_delete_done_mainthread,
                on_phase=self._set_phase,
            )
            self._worker.recursive = bool(self.recursive.get())
            self._worker.start_scan()
        except Exception as ex:
            mb.showerror("Error", str(ex))
            self._set_running(False)

    def _on_stop(self) -> None:
        if self._worker and self._worker.is_running():
            self._enqueue_log("Cancel requested…")
            self._status.configure(text="Cancelling…")
            self._worker.cancel()

    def _on_scan_done_mainthread(self, result: ScanResult) -> None:
        self.after(0, self._on_scan_done, result)

    def _on_delete_done_mainthread(self, deleted: int, errors: int) -> None:
        self.after(0, self._on_delete_done, deleted, errors)

    def _on_scan_done(self, result: ScanResult) -> None:
        self._last_result = result
        dup_files_to_delete = result.duplicate_files_to_delete
        dup_groups = result.duplicate_groups
        empty_count = len(result.empty_files)

        if result.files_total == 0 and dup_groups == 0 and empty_count == 0:
            self._enqueue_log("Nothing to do.")
            self._details_btn.configure(state="disabled")
            self._log_time_taken()
            self._set_running(False)
            return

        if dup_groups == 0 and empty_count == 0:
            self._enqueue_log("0 duplicate or empty files found. Stopping.")
            self._details_btn.configure(state="disabled")
            self._log_time_taken()
            self._set_running(False)
            return

        dup_count = sum(len(v) - 1 for v in result.dup_map.values() if len(v) > 1)

        if self.dry_run.get():
            self._enqueue_log(f"[DRY RUN] {dup_count} duplicates (across {dup_groups} groups) detected.")
            self._enqueue_log(f"[DRY RUN] {empty_count} empty files detected.")
        else:
            self._enqueue_log(f"{dup_count} duplicates (across {dup_groups} groups) found.")
            self._enqueue_log(f"{empty_count} empty files found.")

        self._details_btn.configure(state=("normal" if (dup_groups > 0 or empty_count > 0) else "disabled"))

        if not self.dry_run.get():
            proceed = mb.askyesno(
                "Confirm deletion",
                (
                    f"Delete {len(dup_files_to_delete)} duplicate file(s) (keeping the first in each group)\n"
                    f"and {empty_count} empty file(s)?\n\nThis cannot be undone."
                ),
            )
            if not proceed:
                self._enqueue_log("Deletion cancelled by user.")
                self._log_time_taken()
                self._set_running(False)
                return

        assert self._worker is not None
        self._worker.start_delete(result)

    def _on_delete_done(self, deleted: int, errors: int) -> None:
        if self.dry_run.get():
            self._enqueue_log(f"[DRY RUN] Would delete {deleted} file(s). {errors} error(s) encountered.")
            self._enqueue_log("[DRY RUN] No changes were made.")
        else:
            self._enqueue_log(f"Deleted {deleted} file(s). {errors} error(s).")
            self._enqueue_log("Done. Please check your folder.")
        self._log_time_taken()
        self._set_running(False)

    # ---------- Logging & status ----------
    def _enqueue_log(self, msg: str) -> None:
        timestamp = time.strftime("%H:%M:%S")
        self._log_queue.put(f"[{timestamp}] {msg}")

    def _drain_log_queue(self) -> None:
        try:
            msg = self._log_queue.get_nowait()
            self._append_log(msg)
        except queue.Empty:
            pass
        finally:
            self.after(self._log_delay_ms, self._drain_log_queue)

    def _append_log(self, msg: str) -> None:
        tag = None
        if "[ERROR]" in msg:
            tag = "ERROR"
        elif "[WARN]" in msg:
            tag = "WARN"
        elif "[DRY RUN]" in msg:
            tag = "DRY"
        elif msg.endswith("Done. Please check your folder.") or "Deleted:" in msg:
            tag = "OK"

        self._log.configure(state="normal")
        if tag:
            self._log.insert("end", msg + "\n", tag)
        else:
            self._log.insert("end", msg + "\n")
        self._log.see("end")
        self._log.configure(state="disabled")

    def _clear_log(self) -> None:
        self._log.configure(state="normal")
        self._log.delete("1.0", "end")
        self._log.configure(state="disabled")

    def _export_log(self) -> None:
        content = self._log.get("1.0", "end-1c")
        if not content.strip():
            mb.showinfo("Export log", "Log is empty.")
            return
        save_path = fd.asksaveasfilename(
            title="Save log as",
            defaultextension=".txt",
            filetypes=[("Text Files", "*.txt"), ("All Files", "*.*")],
        )
        if save_path:
            try:
                Path(save_path).write_text(content, encoding="utf-8")
                mb.showinfo("Export log", f"Saved to {save_path}")
            except Exception as ex:
                mb.showerror("Export failed", str(ex))

    def _show_details(self) -> None:
        res = self._last_result
        if not res:
            mb.showinfo("Details", "No results to show yet. Run a scan first.")
            return

        dup_groups_info: list[dict] = []
        total_dups = 0

        def _safe_size(p: Path) -> int:
            try:
                return p.stat().st_size
            except Exception:
                return 0

        for digest, paths in res.dup_map.items():
            if len(paths) > 1:
                keeper_path = paths[0]
                to_delete_paths = list(paths[1:])
                total_dups += len(to_delete_paths)
                delete_bytes = sum(_safe_size(p) for p in to_delete_paths)
                keeper_bytes = _safe_size(keeper_path)
                folders_count = len({str(p.parent) for p in paths})
                dup_groups_info.append(
                    {
                        "keeper": str(keeper_path),
                        "to_delete": [str(p) for p in sorted(to_delete_paths, key=lambda x: str(x).lower())],
                        "digest": digest,
                        "delete_bytes": delete_bytes,
                        "keeper_bytes": keeper_bytes,
                        "folders_count": folders_count,
                        "group_total": len(paths),
                    }
                )

        dup_groups_info.sort(key=lambda g: g["keeper"].lower())

        empty_files = [str(p) for p in res.empty_files]
        empty_files.sort(key=lambda s: s.lower())

        group_count = len(dup_groups_info)
        empty_count = len(empty_files)
        items_count = total_dups + empty_count

        dlg = tk.Toplevel(self)
        dlg.title("Deletion details")
        dlg.geometry("900x560")
        dlg.minsize(760, 460)

        summary = ttk.Frame(dlg)
        summary.pack(fill="x", padx=12, pady=(12, 6))
        summary_text = (
            f"Duplicate groups: {group_count}  |  "
            f"Duplicates to delete: {total_dups}  |  "
            f"Empty files: {empty_count}  |  "
            f"Total items: {items_count}"
        )
        ttk.Label(summary, text=summary_text, style="Subtle.TLabel").pack(side="left")

        def _copy_summary():
            self.clipboard_clear()
            self.clipboard_append(summary_text)
            mb.showinfo("Copied", "Summary copied to clipboard.")

        ttk.Button(summary, text="Copy summary", command=_copy_summary).pack(side="right")

        table_frame = ttk.Frame(dlg)
        table_frame.pack(fill="both", expand=True, padx=12, pady=6)

        cols = ("File", "Reason")
        tree = ttk.Treeview(table_frame, columns=cols, show="tree headings")
        tree.heading("#0", text="Group")
        tree.heading("File", text="File")
        tree.heading("Reason", text="Reason")

        tree.column("#0", width=520, minwidth=220, stretch=False)
        tree.column("File", width=560, minwidth=320, stretch=False)
        tree.column("Reason", width=160, minwidth=120, stretch=False)

        vsb = ttk.Scrollbar(table_frame, orient="vertical", command=tree.yview)
        hsb = ttk.Scrollbar(table_frame, orient="horizontal", command=tree.xview)
        tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)

        tree.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        hsb.grid(row=1, column=0, sticky="ew")
        table_frame.grid_rowconfigure(0, weight=1)
        table_frame.grid_columnconfigure(0, weight=1)

        try:
            tree.tag_configure("summary", foreground="#555555")
        except Exception:
            pass

        for info in dup_groups_info:
            parent_id = tree.insert(
                "",
                "end",
                text=f"Group: {info['keeper']} ({info['group_total'] - 1} duplicates)",
                open=False,
            )
            summary_text2 = (
                f"Duplicates: {info['group_total']} total (keeping 1, deleting {info['group_total'] - 1}) | "
                f"Size to delete: {human_bytes(info['delete_bytes'])} | "
                f"Kept size: {human_bytes(info['keeper_bytes'])} | "
                f"Hash: {info['digest'][:12]}… | Folders: {info['folders_count']}"
            )
            tree.insert(parent_id, "end", text="Summary", values=(summary_text2, "group info"), tags=("summary",))
            for fp in info["to_delete"]:
                tree.insert(parent_id, "end", text="", values=(fp, "duplicate file"))

        if empty_files:
            parent_id = tree.insert("", "end", text=f"Empty files ({len(empty_files)})", open=False)
            tree.insert(
                parent_id,
                "end",
                text="Summary",
                values=("Size to delete: 0 (all are zero bytes)", "group info"),
                tags=("summary",),
            )
            for fp in empty_files:
                tree.insert(parent_id, "end", text="", values=(fp, "empty file"))

        def _copy_selected_path():
            sel = tree.selection()
            if not sel:
                return
            item = tree.item(sel[0])
            vals = item.get("values") or []
            text = ""
            if vals:
                text = str(vals[0])
            elif item.get("text"):
                text = str(item["text"])
            if text:
                self.clipboard_clear()
                self.clipboard_append(text)

        btns = ttk.Frame(dlg)
        btns.pack(fill="x", padx=12, pady=(6, 12))
        ttk.Button(btns, text="Copy selected", command=_copy_selected_path).pack(side="left")
        ttk.Button(btns, text="Close", command=dlg.destroy).pack(side="right")

        dlg.transient(self)
        dlg.grab_set()
        dlg.focus_set()
        dlg.bind("<Escape>", lambda _e: dlg.destroy())

    def _update_subs_indicator(self) -> None:
        self._on_scope_changed()

    def _clear_subselection(self) -> None:
        self._selected_subfolders = []
        self._on_scope_changed()

    def _show_selected(self) -> None:
        if not self._selected_subfolders:
            mb.showinfo("Selected subfolders", "No subfolders selected.")
            return
        dlg = tk.Toplevel(self)
        dlg.title("Selected subfolders")
        dlg.geometry("560x460")
        dlg.resizable(True, True)
        ttk.Label(dlg, text=f"{len(self._selected_subfolders)} subfolder(s) selected:").pack(anchor="w", padx=12, pady=(12, 6))
        box = scrolledtext.ScrolledText(dlg, height=16, wrap="none")
        box.pack(fill="both", expand=True, padx=12, pady=8)
        box.insert("1.0", "\n".join(str(p) for p in self._selected_subfolders))
        box.configure(state="disabled")
        btns = ttk.Frame(dlg)
        btns.pack(fill="x", padx=12, pady=(0, 12))
        ttk.Button(btns, text="Close", command=dlg.destroy).pack(side="right")
        dlg.transient(self)
        dlg.grab_set()
        dlg.focus_set()
        dlg.bind("<Escape>", lambda _e: dlg.destroy())

    def _log_time_taken(self) -> None:
        if self._job_start_perf is not None:
            elapsed = time.perf_counter() - self._job_start_perf
            self._enqueue_log(f"Time taken: {format_duration(elapsed)}")
            self._job_start_perf = None

    def _set_progress(self, value: int, maximum: Optional[int]) -> None:
        def _apply() -> None:
            if maximum is not None:
                self._stop_indeterminate()
                self._progress.configure(maximum=max(1, int(maximum)))
            self._progress.configure(value=int(value))
            mx = int(self._progress.cget("maximum") or 0)
            pct = f"{(value / mx * 100.0):.1f}%" if mx else "—"
            self._status.configure(text=f"{int(value)}/{mx} ({pct})")
        self.after(0, _apply)

    def _start_indeterminate(self, phase: str) -> None:
        self._phase_text.set(phase)
        self._progress.configure(mode="indeterminate")
        self._progress.start(10)
        self._status.configure(text="Working…")

    def _stop_indeterminate(self) -> None:
        try:
            self._progress.stop()
        except Exception:
            pass
        self._progress.configure(mode="determinate")

    def _set_running(self, running: bool) -> None:
        # Hard-lock the main actions first
        self._scan_btn.configure(state=("disabled" if running else "normal"))
        self._stop_btn.configure(state=("normal" if running else "disabled"))

        # Disable/enable the rest
        state = "disabled" if running else "normal"

        # Disable everything that can change the scan target during a run
        for w in (self._pick_btn, self._clear_subs_btn, self._scope_combo, self._show_selected_btn, self._recurse_chk,
                  self._details_btn):
            w.configure(state=state)

        # Now re-apply nuanced rules ONLY when NOT running
        if not running:
            # Restore the "scope changed" logic (pick/clear/view enabled only when relevant)
            self._on_scope_changed()
            # Details button only if we have results
            try:
                can_details = bool(self._last_result and (
                            self._last_result.duplicate_groups > 0 or len(self._last_result.empty_files) > 0))
                self._details_btn.configure(state=("normal" if can_details else "disabled"))
            except Exception:
                pass
        else:
            # While running, never allow Details
            self._details_btn.configure(state="disabled")

    def _log_banner(self) -> None:
        mode = "[DRY RUN]" if self.dry_run.get() else "[DELETE]"
        self._enqueue_log("=" * 72)
        self._enqueue_log(f"Starting scan {mode}")
        self._enqueue_log(self._scan_hint_text())
        if self.recursive.get():
            self._enqueue_log("Scope: Recursive (all nested subfolders)")
        else:
            scope_label = SCOPE_LABELS.get(self.scope.get(), self.scope.get())
            self._enqueue_log(f"Scope: {scope_label}")
            if self.scope.get() == "pick_subs":
                self._enqueue_log(f"Picked subfolders: {len(self._selected_subfolders)}")
        self._enqueue_log("=" * 72)


class SubfolderSelector(tk.Toplevel):
    def __init__(self, master: tk.Misc, root: Path, preselected: Optional[List[Path]] = None) -> None:
        super().__init__(master)
        self.title("Pick immediate subfolders")
        self.geometry("620x480")
        self.minsize(560, 420)
        self.result: Optional[List[Path]] = None
        self.root = root
        self._preselected = {p.resolve() for p in (preselected or [])}

        header = ttk.Frame(self)
        header.pack(fill="x", padx=12, pady=(12, 6))
        ttk.Label(header, text=f"Root: {root}", style="Subtle.TLabel").pack(side="left")

        search_row = ttk.Frame(self)
        search_row.pack(fill="x", padx=12, pady=(6, 0))
        ttk.Label(search_row, text="Filter:").pack(side="left")
        self._filter_var = tk.StringVar(value="")
        ent = ttk.Entry(search_row, textvariable=self._filter_var)
        ent.pack(side="left", fill="x", expand=True, padx=(6, 0))
        self._filter_var.trace_add("write", lambda *_: self._apply_filter())

        ttk.Label(self, text="Select subfolders to include:").pack(anchor="w", padx=12, pady=(8, 0))

        list_frame = ttk.Frame(self)
        list_frame.pack(fill="both", expand=True, padx=12, pady=8)

        self._list = tk.Listbox(list_frame, selectmode="extended")
        vsb = ttk.Scrollbar(list_frame, orient="vertical", command=self._list.yview)
        self._list.configure(yscrollcommand=vsb.set)

        self._list.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        list_frame.grid_rowconfigure(0, weight=1)
        list_frame.grid_columnconfigure(0, weight=1)

        btns = ttk.Frame(self)
        btns.pack(fill="x", padx=12, pady=(0, 12))
        ttk.Button(btns, text="Select All", command=self._select_all).pack(side="left")
        ttk.Button(btns, text="Select None", command=self._select_none).pack(side="left", padx=6)
        ttk.Button(btns, text="OK", style="Accent.TButton", command=self._ok).pack(side="right")
        ttk.Button(btns, text="Cancel", command=self._cancel).pack(side="right", padx=(0, 6))

        self._populate()
        ent.focus_set()

        self.bind("<Return>", lambda _: self._ok())
        self.bind("<Escape>", lambda _: self._cancel())

    def _populate(self) -> None:
        self._subs_all: List[Path] = [p for p in sorted(self.root.iterdir()) if p.is_dir()]
        self._subs_filtered: List[Path] = []
        self._apply_filter(initial=True)

    def _apply_filter(self, initial: bool = False) -> None:
        q = (self._filter_var.get() or "").strip().lower()
        self._list.delete(0, "end")

        if not q:
            self._subs_filtered = list(self._subs_all)
        else:
            self._subs_filtered = [p for p in self._subs_all if q in p.name.lower()]

        for p in self._subs_filtered:
            self._list.insert("end", p.name)

        if initial:
            # restore preselected
            for i, p in enumerate(self._subs_filtered):
                try:
                    if p.resolve() in self._preselected:
                        self._list.select_set(i)
                except Exception:
                    pass

    def _select_all(self) -> None:
        self._list.select_set(0, "end")

    def _select_none(self) -> None:
        self._list.selection_clear(0, "end")

    def _ok(self) -> None:
        idxs = list(self._list.curselection())
        self.result = [self._subs_filtered[i] for i in idxs]
        self.destroy()

    def _cancel(self) -> None:
        self.result = None
        self.destroy()


if __name__ == "__main__":
    app = App()
    app.mainloop()

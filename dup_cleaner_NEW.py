from __future__ import annotations

import hashlib
import os
import queue
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional

import tkinter as tk
from tkinter import filedialog as fd
from tkinter import messagebox as mb
from tkinter import scrolledtext
from tkinter import ttk


# ----------------------------
# Config
# ----------------------------
APP_TITLE = "Duplicate & Empty File Cleaner"
APP_SIZE = "1000x760"
HASH_BUFSIZE = 1 << 20  # 1 MiB

# Compact labels for scope control
SCOPE_OPTIONS = [
    ("only_root", "Only selected folder"),
    ("pick_subs", "Pick subfolders…"),
    ("all_subs", "All immediate subfolders"),
]
SCOPE_LABELS = {k: v for k, v in SCOPE_OPTIONS}
SCOPE_BY_LABEL = {v: k for k, v in SCOPE_OPTIONS}

# Delay between log lines (ms) to keep a readable cadence
LOG_DELAY_MS = 100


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
        widget.bind("<Enter>", self._show)
        widget.bind("<Leave>", self._hide)

    def _show(self, _evt=None):
        if self.tip is not None:
            return
        text = self.text_fn() or ""
        if not text.strip():
            return
        self.tip = tk.Toplevel(self.widget)
        self.tip.wm_overrideredirect(True)
        self.tip.attributes("-topmost", True)
        lbl = ttk.Label(self.tip, text=text, relief="solid", borderwidth=1, background="#ffffe0")
        lbl.pack(ipadx=6, ipady=4)
        # Position near the cursor
        x = self.widget.winfo_rootx() + 10
        y = self.widget.winfo_rooty() + self.widget.winfo_height() + 6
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
    """Compute SHA-256 in streaming chunks.

    Args:
        path: file to hash
        bufsize: chunk size
        check_cancel: optional callback returning True if should cancel
    """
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
        # Keep the first file in each group, delete the rest
        to_delete: List[Path] = []
        for paths in self.dup_map.values():
            if len(paths) > 1:
                to_delete.extend(paths[1:])
        return to_delete


# ----------------------------
# Worker that scans (phase 1) and optionally deletes (phase 2)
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
    ) -> None:
        self.root = root
        self.allowed_dirs = allowed_dirs
        self.dry_run = dry_run
        self.log = log
        self.progress = progress
        self.on_scan_done = on_scan_done
        self.on_delete_done = on_delete_done
        self.recursive: bool = False  # default; app may set before start
        self._cancel = threading.Event()
        # Dry-run header guard: ensure we only print the header once per run
        self._dryrun_header_printed: bool = False
        self._thread: Optional[threading.Thread] = None

    # Public API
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

    # Internals
    def _check_cancel(self) -> bool:
        return self._cancel.is_set()

    def _scan_thread(self) -> None:
        try:
            self.log(f"Scanning… Root: {self.root}")
            total_files = count_files(self.allowed_dirs, recursive=self.recursive, check_cancel=self._check_cancel)
            self.progress(0, total_files)
            empty_files: List[Path] = []
            dup_map: Dict[str, List[Path]] = {}
            processed = 0

            # Iterate files (recursive if enabled)
            def _iter_files():
                for base in self.allowed_dirs:
                    if self.recursive:
                        for dirpath, _subdirs, files in os.walk(base):
                            for fn in files:
                                yield Path(dirpath) / fn
                    else:
                        for entry in base.iterdir():
                            if entry.is_file():
                                yield entry

            for entry in _iter_files():
                    if self._check_cancel():
                        raise Cancelled()
                    if not entry.is_file():
                        continue
                    try:
                        if entry.stat().st_size == 0:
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
            self.on_scan_done(
                ScanResult(self.root, self.allowed_dirs, 0, [], {})
            )
        except Exception as ex:  # unexpected
            self.log(f"[ERROR] Scan failed: {ex}")
            self.on_scan_done(
                ScanResult(self.root, self.allowed_dirs, 0, [], {})
            )

    def _delete_thread(self, result: ScanResult) -> None:
        try:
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
                    reason = "duplicate file" if p in dup_set else "empty file" if p in empty_set else "file"
                    if self.dry_run:
                        # print dry-run header once, then list file paths
                        if not self._dryrun_header_printed:
                            self.log("[DRY RUN] Would delete the following files:")
                            self._dryrun_header_printed = True
                        self.log(str(p))
                        deleted += 1  # count as 'would delete'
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

        # State
        self.dry_run = tk.BooleanVar(value=True)
        self.scope = tk.StringVar(value="only_root")  # only_root | pick_subs | all_subs
        self.folder = tk.StringVar(value="")
        self._selected_subfolders: List[Path] = []
        self._log_queue: "queue.Queue[str]" = queue.Queue()
        self._worker: Optional[CleanerWorker] = None
        self.recursive = tk.BooleanVar(value=False)  # recursion toggle
        self._last_result: Optional[ScanResult] = None  # for Details dialog

        # pacing + timing
        self._log_delay_ms: int = LOG_DELAY_MS
        self._job_start_perf: Optional[float] = None

        # Build UI
        self._build_header()
        self._build_controls()
        self._build_log_area()
        self._build_status_bar()

        # Periodically drain log queue
        self.after(80, self._drain_log_queue)

    # ---------- Styling ----------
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

    # ---------- Layout ----------
    def _build_header(self) -> None:
        top = ttk.Frame(self)
        top.pack(fill="x", padx=16, pady=(16, 8))

        lbl = ttk.Label(top, text=APP_TITLE, style="Header.TLabel")
        lbl.pack(side="left")

        self._mode_badge = ttk.Label(top, text="[DRY RUN]", foreground="#b91c1c")
        self._mode_badge.pack(side="left", padx=(10, 0))

        self._hint = ttk.Label(top, text=self._scan_hint_text(), style="Subtle.TLabel")
        self._hint.pack(side="right")

    def _build_controls(self) -> None:
        box = ttk.Frame(self)
        box.pack(fill="x", padx=16, pady=8)

        # Folder picker row
        row1 = ttk.Frame(box)
        row1.pack(fill="x", pady=6)
        ttk.Label(row1, text="Folder:").pack(side="left")
        entry = ttk.Entry(row1, textvariable=self.folder)
        entry.pack(side="left", fill="x", expand=True, padx=8)
        ttk.Button(row1, text="Browse…", command=self._on_browse).pack(side="left")

        # Mode + scope row
        row2 = ttk.Frame(box)
        row2.pack(fill="x", pady=6)

        mode = ttk.Labelframe(row2, text="Run Mode")
        mode.pack(side="left", padx=(0, 12))
        ttk.Radiobutton(mode, text="Dry Run (no changes)", variable=self.dry_run, value=True, command=self._on_mode_toggle).pack(anchor="w", padx=8, pady=4)
        ttk.Radiobutton(mode, text="Delete Files (apply changes)", variable=self.dry_run, value=False, command=self._on_mode_toggle).pack(anchor="w", padx=8, pady=(0, 8))                # Compact scope control (combobox)
        scope_box = ttk.Frame(row2)
        scope_box.pack(side="left", padx=(0, 12), fill="x")
        ttk.Label(scope_box, text="Scope:").pack(side="left", padx=(0,6))
        self._scope_combo = ttk.Combobox(scope_box, state="readonly", width=28,
                                         values=[label for _, label in SCOPE_OPTIONS])
        self._scope_combo.pack(side="left")
        self._scope_combo.bind("<<ComboboxSelected>>", self._on_scope_combo)
        # Button appears only when 'Pick subfolders…' is selected
        self._pick_btn = ttk.Button(scope_box, text="Choose…", command=self._open_subselector, state="disabled")
        self._pick_btn.pack(side="left", padx=6)
        # Selection indicator + clear button
        self._show_selected_btn = ttk.Button(scope_box, text="Selected", command=self._show_selected, state="disabled")
        self._show_selected_btn.pack(side="left", padx=(6, 0))
        self._clear_subs_btn = ttk.Button(scope_box, text="Clear", command=lambda: self._clear_subselection(), state="disabled")
        self._clear_subs_btn.pack(side="left", padx=(6, 0))

        # Recursion toggle (compact)
        self._recurse_chk = ttk.Checkbutton(row2, text="Recursive", variable=self.recursive, command=self._on_recursive_toggle)
        self._recurse_chk.pack(side="left", padx=(8, 0))

        # Initial value
        self._scope_combo.set(SCOPE_LABELS[self.scope.get()])
        self._on_scope_changed()

        # Actions row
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
        ttk.Button(row3, text="Exit", command=self.destroy).pack(side="right")

    def _build_log_area(self) -> None:
        mid = ttk.Frame(self)
        mid.pack(fill="both", expand=True, padx=16, pady=8)

        self._log = scrolledtext.ScrolledText(mid, height=24, font=("Courier New", 10))
        self._log.pack(fill="both", expand=True)
        self._log.configure(state="disabled")

    def _build_status_bar(self) -> None:
        bar = ttk.Frame(self)
        bar.pack(fill="x", padx=16, pady=(0, 12))
        self._progress = ttk.Progressbar(bar, mode="determinate")
        self._progress.pack(fill="x", side="left", expand=True)
        self._status = ttk.Label(bar, text="Idle", padding=(10, 0))
        self._status.pack(side="left")

    # ---------- UI callbacks ----------
    def _on_browse(self) -> None:
        folder = fd.askdirectory(title="Select a folder to scan", mustexist=True)
        if folder:
            self.folder.set(folder)

    def _on_mode_toggle(self) -> None:
        self._mode_badge.configure(text="[DRY RUN]" if self.dry_run.get() else "[DELETE]")
        self._mode_badge.configure(foreground="#b91c1c" if self.dry_run.get() else "#1f2937")
        self._hint.configure(text=self._scan_hint_text())

    def _scan_hint_text(self) -> str:
        return "Recursive scan (all nested subfolders)." if self.recursive.get() else "Immediate files only (non-recursive)."

    def _on_recursive_toggle(self) -> None:
        self._hint.configure(text=self._scan_hint_text())
        # Disable subfolder choosing UI when recursive is enabled
        self._on_scope_changed()

    def _on_scope_changed(self) -> None:
        self._pick_btn.configure(state=("normal" if (self.scope.get() == "pick_subs" and not self.recursive.get()) else "disabled"))
        # Enable clear button only if in pick_subs and have a selection
        allow_clear = self.scope.get() == "pick_subs" and bool(self._selected_subfolders) and not self.recursive.get()
        self._clear_subs_btn.configure(state=("normal" if allow_clear else "disabled"))
        # Enable "Selected" viewer only if in pick_subs and have a selection
        allow_view = self.scope.get() == "pick_subs" and bool(self._selected_subfolders) and not self.recursive.get()
        self._show_selected_btn.configure(state=("normal" if allow_view else "disabled"))

    def _on_scope_combo(self, _event=None) -> None:
        # Map human-readable label back to internal value
        label = self._scope_combo.get()
        key = SCOPE_BY_LABEL.get(label, "only_root")
        self.scope.set(key)
        self._on_scope_changed()

    def _open_subselector(self) -> None:
        root_path = Path(self.folder.get())
        if not root_path.exists() or not root_path.is_dir():
            mb.showwarning("Select folder", "Please choose a valid folder first.")
            return
        dlg = SubfolderSelector(self, root_path)
        self.wait_window(dlg)
        if dlg.result is not None:
            self._selected_subfolders = dlg.result
            self._update_subs_indicator()

    def _on_scan(self) -> None:
        try:
            root_path = Path(self.folder.get())
            if not root_path.exists() or not root_path.is_dir():
                mb.showerror("Invalid folder", "Please select a valid folder to scan.")
                return

            # Build allowed dirs based on scope
            allowed_dirs: List[Path] = []
            if self.scope.get() == "all_subs":
                allowed_dirs.extend([p for p in sorted(root_path.iterdir()) if p.is_dir()])
            elif self.scope.get() == "pick_subs":
                if not self._selected_subfolders:
                    if not mb.askyesno("No subfolders selected", "No subfolders chosen. Scan only the selected folder?"):
                        return
                else:
                    allowed_dirs.extend(self._selected_subfolders)
            # Always include root (to match original behavior)
            allowed_dirs.append(root_path)

            # Prepare worker
            self._job_start_perf = time.perf_counter()
            self._set_running(True)
            self._clear_progress()
            self._log_banner()

            self._worker = CleanerWorker(
                root=root_path,
                allowed_dirs=allowed_dirs,
                dry_run=self.dry_run.get(),
                log=self._enqueue_log,
                progress=self._set_progress,
                on_scan_done=self._on_scan_done_mainthread,
                on_delete_done=self._on_delete_done_mainthread,
            )
            # apply recursion choice
            try:
                self._worker.recursive = bool(self.recursive.get())
            except Exception:
                pass
            self._worker.start_scan()
        except Exception as ex:
            mb.showerror("Error", str(ex))
            self._set_running(False)

    def _on_stop(self) -> None:
        if self._worker and self._worker.is_running():
            self._worker.cancel()

    def _on_scan_done_mainthread(self, result: ScanResult) -> None:
        # Called from worker thread — marshal to main thread
        self.after(0, self._on_scan_done, result)

    def _on_delete_done_mainthread(self, deleted: int, errors: int) -> None:
        # Called from worker thread — marshal to main thread
        self.after(0, self._on_delete_done, deleted, errors)

    def _on_scan_done(self, result: ScanResult) -> None:
        self._last_result = result
        dup_files_to_delete = result.duplicate_files_to_delete
        dup_groups = result.duplicate_groups
        empty_count = len(result.empty_files)

        if result.files_total == 0 and dup_groups == 0 and empty_count == 0:
            self._enqueue_log("Nothing to do.")
            # Update Details button state
            self._details_btn.configure(state="disabled")
            self._log_time_taken()
            self._set_running(False)
            return

        if dup_groups == 0 and empty_count == 0:
            self._enqueue_log("0 duplicate or empty files found. Stopping.")
            # Update Details button state
            self._details_btn.configure(state="disabled")
            self._log_time_taken()
            self._set_running(False)
            return

        # Summary
        if self.dry_run.get():
            self._enqueue_log(
                f"[DRY RUN] {sum(len(v)-1 for v in result.dup_map.values() if len(v)>1)} duplicates (across {dup_groups} groups) detected."
            )
            self._enqueue_log(f"[DRY RUN] {empty_count} empty files detected.")
        else:
            self._enqueue_log(
                f"{sum(len(v)-1 for v in result.dup_map.values() if len(v)>1)} duplicates (across {dup_groups} groups) found."
            )
            self._enqueue_log(f"{empty_count} empty files found.")

        # If delete mode, confirm before proceeding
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
                self._set_running(False)
                return

        # Enable Details button now that results exist
        try:
            self._details_btn.configure(state=("normal" if (dup_groups > 0 or empty_count > 0) else "disabled"))
        except Exception:
            pass

        # Begin deletion phase (or dry-run listing)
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
        # Emit at most one message per tick to keep a readable cadence
        try:
            msg = self._log_queue.get_nowait()
            self._append_log(msg)
        except queue.Empty:
            pass
        finally:
            self.after(self._log_delay_ms, self._drain_log_queue)

    def _append_log(self, msg: str) -> None:
        self._log.configure(state="normal")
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

    def _open_text_viewer(self, title: str, content: str, description: str | None = None) -> None:
        dlg = tk.Toplevel(self)
        dlg.title(title)
        dlg.geometry("860x520")
        dlg.minsize(720, 420)
        if description:
            ttk.Label(dlg, text=description, wraplength=820, style="Subtle.TLabel").pack(fill="x", padx=12, pady=(12, 6))
        box = scrolledtext.ScrolledText(dlg, height=16)
        box.pack(fill="both", expand=True, padx=12, pady=(6, 12))
        box.insert("1.0", content or "(empty)")
        box.configure(state="disabled")
        btns = ttk.Frame(dlg)
        btns.pack(fill="x", padx=12, pady=(0, 12))
        ttk.Button(btns, text="Close", command=dlg.destroy).pack(side="right")
        dlg.transient(self)
        dlg.grab_set()
        dlg.focus_set()
        dlg.bind("<Escape>", lambda _e: dlg.destroy())

    def _open_list_viewer(self, title: str, items: list[str], description: str | None = None) -> None:
        self._open_text_viewer(title, "".join(items), description)

    def _show_details(self) -> None:
        res = self._last_result
        if not res:
            mb.showinfo("Details", "No results to show yet. Run a scan first.")
            return

        # Build duplicate groups with metadata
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

        # Sort groups by keeper for readability
        dup_groups_info.sort(key=lambda g: g["keeper"].lower())

        empty_files = [str(p) for p in res.empty_files]
        empty_files.sort(key=lambda s: s.lower())

        group_count = len(dup_groups_info)
        empty_count = len(empty_files)
        items_count = total_dups + empty_count

        dlg = tk.Toplevel(self)
        dlg.title("Deletion details")
        dlg.geometry("860x520")
        dlg.minsize(720, 420)

        # Summary bar at the top
        summary = ttk.Frame(dlg)
        summary.pack(fill="x", padx=12, pady=(12, 6))
        ttk.Label(
            summary,
            text=(
                f"Duplicate groups: {group_count}  |  "
                f"Duplicates to delete: {total_dups}  |  "
                f"Empty files: {empty_count}  |  "
                f"Total items: {items_count}"
            ),
            style="Subtle.TLabel",
        ).pack(side="left")

        # Tree (hierarchical) with both scrollbars via grid
        table_frame = ttk.Frame(dlg)
        table_frame.pack(fill="both", expand=True, padx=12, pady=6)

        cols = ("File", "Reason")
        tree = ttk.Treeview(table_frame, columns=cols, show="tree headings")
        tree.heading("#0", text="Group")
        tree.heading("File", text="File")
        tree.heading("Reason", text="Reason")

        # Make columns wide so horizontal scroll engages
        tree.column("#0", width=480, minwidth=200, stretch=False)
        tree.column("File", width=520, minwidth=300, stretch=False)
        tree.column("Reason", width=140, minwidth=100, stretch=False)

        vsb = ttk.Scrollbar(table_frame, orient="vertical", command=tree.yview)
        hsb = ttk.Scrollbar(table_frame, orient="horizontal", command=tree.xview)
        tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)

        tree.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        hsb.grid(row=1, column=0, sticky="ew")
        table_frame.grid_rowconfigure(0, weight=1)
        table_frame.grid_columnconfigure(0, weight=1)

        # Style for summary child rows
        try:
            tree.tag_configure("summary", foreground="#555555")
        except Exception:
            pass

        # Insert duplicate groups with a summary child row
        for info in dup_groups_info:
            parent_id = tree.insert(
                "",
                "end",
                text=f"Group: {info['keeper']} ({info['group_total'] - 1} duplicates)",
                open=False,
            )
            summary_text = (
                f"Duplicates: {info['group_total']} total (keeping 1, deleting {info['group_total'] - 1}) | "
                f"Size to delete: {human_bytes(info['delete_bytes'])} | "
                f"Kept size: {human_bytes(info['keeper_bytes'])} | "
                f"Hash: {info['digest'][:12]}… | Folders: {info['folders_count']}"
            )
            tree.insert(parent_id, "end", text="Summary", values=(summary_text, "group info"), tags=("summary",))
            for fp in info["to_delete"]:
                tree.insert(parent_id, "end", text="", values=(fp, "duplicate file"))

        # Insert empty files group with summary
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

        # Buttons
        btns = ttk.Frame(dlg)
        btns.pack(fill="x", padx=12, pady=(6, 12))
        ttk.Button(btns, text="Close", command=dlg.destroy).pack(side="right")

        dlg.transient(self)
        dlg.grab_set()
        dlg.focus_set()
        dlg.bind("<Escape>", lambda _e: dlg.destroy())

    def _update_subs_indicator(self) -> None:
        count = len(self._selected_subfolders)
        # Enable only in pick_subs and when there is at least one selection
        enable = (self.scope.get() == "pick_subs" and count > 0 and not (self._worker and self._worker.is_running()) and not self.recursive.get())
        try:
            self._show_selected_btn.configure(state=("normal" if enable else "disabled"))
        except Exception:
            pass
        self._on_scope_changed()

    def _clear_subselection(self) -> None:
        self._selected_subfolders = []
        self._update_subs_indicator()

    def _show_selected(self) -> None:
        if not self._selected_subfolders:
            mb.showinfo("Selected subfolders", "No subfolders selected.")
            return
        dlg = tk.Toplevel(self)
        dlg.title("Selected subfolders")
        dlg.geometry("520x420")
        dlg.resizable(True, True)
        ttk.Label(dlg, text=f"{len(self._selected_subfolders)} subfolder(s) selected:").pack(anchor="w", padx=12, pady=(12, 6))
        box = scrolledtext.ScrolledText(dlg, height=16)
        box.pack(fill="both", expand=True, padx=12, pady=8)
        box.insert("1.0", "".join(str(p) for p in self._selected_subfolders))
        box.configure(state="disabled")
        btns = ttk.Frame(dlg)
        btns.pack(fill="x", padx=12, pady=(0, 12))
        ttk.Button(btns, text="Close", command=dlg.destroy).pack(side="right")
        dlg.transient(self)
        dlg.grab_set()
        dlg.focus_set()
        dlg.bind("<Escape>", lambda _e: dlg.destroy())

    # Small wrapper to appease static analyzers and IDE inspections
    def _on_clear_subs_click(self) -> None:
        self._clear_subselection()

    def _log_time_taken(self) -> None:
        if self._job_start_perf is not None:
            elapsed = time.perf_counter() - self._job_start_perf
            self._enqueue_log(f"Time taken: {format_duration(elapsed)}")
            self._job_start_perf = None

    def _set_progress(self, value: int, maximum: Optional[int]) -> None:
        # May be called from worker thread — marshal to main thread
        def _apply() -> None:
            if maximum is not None:
                self._progress.configure(maximum=maximum)
            self._progress.configure(value=value)
            self._status.configure(text=f"Processed {int(value)}/{int(self._progress.cget('maximum') or 0)}")
        self.after(0, _apply)

    def _clear_progress(self) -> None:
        self._progress.configure(value=0, maximum=100)
        self._status.configure(text="Idle")

    def _set_running(self, running: bool) -> None:
        # Enable/disable controls
        state = "disabled" if running else "normal"
        for w in (self._scan_btn, self._pick_btn, self._clear_subs_btn, self._scope_combo, self._show_selected_btn, self._recurse_chk, self._details_btn):
            if w is self._pick_btn:
                # pick button only available in pick_subs mode
                w.configure(state=(state if (self.scope.get() == "pick_subs" and not running and not self.recursive.get()) else "disabled"))
            elif w is self._clear_subs_btn:
                allow_clear = (self.scope.get() == "pick_subs" and bool(self._selected_subfolders) and not running and not self.recursive.get())
                w.configure(state=("normal" if allow_clear else "disabled"))
            elif w is self._show_selected_btn:
                allow_view = (self.scope.get() == "pick_subs" and bool(self._selected_subfolders) and not running and not self.recursive.get())
                w.configure(state=("normal" if allow_view else "disabled"))
            else:
                w.configure(state=state)
        self._stop_btn.configure(state=("normal" if running else "disabled"))

    def _log_banner(self) -> None:
        mode = "[DRY RUN]" if self.dry_run.get() else "[DELETE]"
        self._enqueue_log("=" * 72)
        self._enqueue_log(f"Starting scan {mode}")
        self._enqueue_log(self._scan_hint_text())
        self._enqueue_log("=" * 72)


class SubfolderSelector(tk.Toplevel):
    def __init__(self, master: tk.Misc, root: Path) -> None:
        super().__init__(master)
        self.title("Pick immediate subfolders")
        self.geometry("520x420")
        self.resizable(False, False)
        self.result: Optional[List[Path]] = None
        self.root = root

        ttk.Label(self, text=f"Root: {root}").pack(fill="x", padx=12, pady=(12, 6))
        ttk.Label(self, text="Select subfolders to include:").pack(anchor="w", padx=12)

        self._list = tk.Listbox(self, selectmode="extended")
        self._list.pack(fill="both", expand=True, padx=12, pady=8)

        btns = ttk.Frame(self)
        btns.pack(fill="x", padx=12, pady=(0, 12))
        ttk.Button(btns, text="Select All", command=self._select_all).pack(side="left")
        ttk.Button(btns, text="Select None", command=self._select_none).pack(side="left", padx=6)
        ttk.Button(btns, text="OK", style="Accent.TButton", command=self._ok).pack(side="right")
        ttk.Button(btns, text="Cancel", command=self._cancel).pack(side="right", padx=(0, 6))

        self._populate()
        self._list.focus_set()

        self.bind("<Return>", lambda _: self._ok())
        self.bind("<Escape>", lambda _: self._cancel())

    def _populate(self) -> None:
        self._subs: List[Path] = [p for p in sorted(self.root.iterdir()) if p.is_dir()]
        for p in self._subs:
            self._list.insert("end", p.name)

    def _select_all(self) -> None:
        self._list.select_set(0, "end")

    def _select_none(self) -> None:
        self._list.selection_clear(0, "end")

    def _ok(self) -> None:
        idxs = list(self._list.curselection())
        self.result = [self._subs[i] for i in idxs]
        self.destroy()

    def _cancel(self) -> None:
        self.result = None
        self.destroy()


# ----------------------------
# Entrypoint
# ----------------------------
if __name__ == "__main__":
    app = App()
    app.mainloop()

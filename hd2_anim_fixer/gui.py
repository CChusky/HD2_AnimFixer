"""Bilingual (ZH/EN) Tkinter GUI with native Windows WM_DROPFILES drag-and-drop support."""

from __future__ import annotations

import ctypes
import os
import queue
import threading
import tkinter as tk
from ctypes import wintypes
from pathlib import Path
from tkinter import filedialog, messagebox, scrolledtext, ttk
from typing import Callable, List, Optional

from .cli import format_report
from .fixer import fix_targets
from .game_index import TOOL_ROOT, BoneSnapshotStore, GameIndex, find_game_data_dir
from .i18n import detect_system_lang, set_default_lang, tr

WM_DROPFILES = 0x0233
WM_COPYGLOBALDATA = 0x0049
WM_COPYDATA = 0x004A
WM_NCDESTROY = 0x0082
MSGFLT_ADD = 1
MSGFLT_ALLOW = 1
GWLP_WNDPROC = -4
GA_ROOT = 2


def _enable_dpi_awareness() -> None:
    if os.name != "nt":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


class _WinDragDropHook:
    """Pure-stdlib Windows WM_DROPFILES hook for Tkinter windows and child widgets."""

    def __init__(self, widget: tk.Misc, on_drop: Callable[[List[Path]], None], extra_widgets: Optional[List[tk.Misc]] = None):
        self.widget = widget
        self.on_drop = on_drop
        self.extra_widgets = list(extra_widgets or [])
        self._wndproc_ref = None
        self._orig_wndprocs: dict[int, int] = {}
        self._orig_wndproc = None
        if os.name == "nt":
            self._install()

    def _install(self) -> None:
        user32 = ctypes.windll.user32
        shell32 = ctypes.windll.shell32
        is_64 = ctypes.sizeof(ctypes.c_void_p) == 8
        LRESULT = ctypes.c_longlong if is_64 else ctypes.c_long

        WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

        get_ancestor = user32.GetAncestor
        get_ancestor.argtypes = [wintypes.HWND, wintypes.UINT]
        get_ancestor.restype = wintypes.HWND

        drag_accept = shell32.DragAcceptFiles
        drag_accept.argtypes = [wintypes.HWND, wintypes.BOOL]
        drag_accept.restype = None

        drag_query = shell32.DragQueryFileW
        drag_query.argtypes = [wintypes.HANDLE, wintypes.UINT, wintypes.LPWSTR, wintypes.UINT]
        drag_query.restype = wintypes.UINT

        drag_finish = shell32.DragFinish
        drag_finish.argtypes = [wintypes.HANDLE]
        drag_finish.restype = None

        call_wndproc = user32.CallWindowProcW
        call_wndproc.argtypes = [ctypes.c_void_p, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        call_wndproc.restype = LRESULT

        set_wnd_long = user32.SetWindowLongPtrW if is_64 else user32.SetWindowLongW
        set_wnd_long.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_void_p]
        set_wnd_long.restype = ctypes.c_void_p

        try:
            proc_filter = user32.ChangeWindowMessageFilter
            proc_filter.argtypes = [wintypes.UINT, wintypes.DWORD]
            proc_filter.restype = wintypes.BOOL
        except AttributeError:
            proc_filter = None

        try:
            change_filter = user32.ChangeWindowMessageFilterEx
            change_filter.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.DWORD, ctypes.c_void_p]
            change_filter.restype = wintypes.BOOL
        except AttributeError:
            change_filter = None

        # Process-wide UIPI allowance so non-elevated Explorer can drop onto elevated processes too.
        if proc_filter is not None:
            for msg in (WM_DROPFILES, WM_COPYGLOBALDATA, WM_COPYDATA):
                try:
                    proc_filter(msg, MSGFLT_ADD)
                except Exception:
                    pass

        self.widget.update_idletasks()
        inner_hwnd = int(self.widget.winfo_id())
        top_hwnd = int(get_ancestor(inner_hwnd, GA_ROOT) or inner_hwnd)

        # Collect top frame, inner TkChild client window, and target drop widgets so WM_DROPFILES
        # is never swallowed by an unhooked child/inner HWND carrying WS_EX_ACCEPTFILES.
        target_hwnds = []
        for cand in [top_hwnd, inner_hwnd] + [int(w.winfo_id()) for w in self.extra_widgets]:
            if cand and cand not in target_hwnds:
                target_hwnds.append(cand)

        def _proc(hwnd, msg, wparam, lparam):
            hkey = int(hwnd or 0)
            if msg == WM_DROPFILES:
                hdrop = wintypes.HANDLE(wparam)
                cnt = drag_query(hdrop, 0xFFFFFFFF, None, 0)
                paths: List[Path] = []
                for idx in range(cnt):
                    ln = drag_query(hdrop, idx, None, 0)
                    buf = ctypes.create_unicode_buffer(ln + 2)
                    drag_query(hdrop, idx, buf, ln + 1)
                    if buf.value:
                        paths.append(Path(buf.value))
                drag_finish(hdrop)
                if paths:
                    # Pure Python enqueue only; never call Tkinter/Tcl from inside Win32 WndProc!
                    self.on_drop(paths)
                return 0
            orig = self._orig_wndprocs.get(hkey)
            if msg == WM_NCDESTROY and orig:
                self._orig_wndprocs.pop(hkey, None)
                set_wnd_long(hwnd, GWLP_WNDPROC, orig)
                return call_wndproc(orig, hwnd, msg, wparam, lparam)
            if orig:
                return call_wndproc(orig, hwnd, msg, wparam, lparam)
            return 0

        self._wndproc_ref = WNDPROC(_proc)
        proc_ptr = ctypes.cast(self._wndproc_ref, ctypes.c_void_p)
        for hwnd in target_hwnds:
            drag_accept(hwnd, True)
            if change_filter is not None:
                for msg in (WM_DROPFILES, WM_COPYGLOBALDATA, WM_COPYDATA):
                    try:
                        change_filter(hwnd, msg, MSGFLT_ALLOW, None)
                    except Exception:
                        pass
            orig = set_wnd_long(hwnd, GWLP_WNDPROC, proc_ptr)
            if orig:
                self._orig_wndprocs[hwnd] = orig
        self._orig_wndproc = self._orig_wndprocs.get(top_hwnd) or next(iter(self._orig_wndprocs.values()), None)


class AnimFixerGUI:
    def __init__(
        self,
        initial_paths: Optional[List[Path]] = None,
        game_data: Optional[Path] = None,
        lang: Optional[str] = None,
        reverse: bool = False,
    ):
        _enable_dpi_awareness()
        self.lang = set_default_lang(lang or detect_system_lang())
        self.root = tk.Tk()
        self.root.geometry("880x740")
        self.root.minsize(740, 620)

        self.queue: queue.Queue = queue.Queue()
        self.busy = False
        self.targets: List[Path] = []
        self.status_key = "gui.status.ready"

        found_gd = find_game_data_dir(game_data)
        self.direction_var = tk.StringVar(value="reverse" if reverse else "forward")
        self.game_data_var = tk.StringVar(value=str(found_gd) if found_gd else "")
        self.old_bones_var = tk.StringVar(value="")
        self.dry_run_var = tk.BooleanVar(value=False)
        self.zip_inplace_var = tk.BooleanVar(value=False)
        self.force_custom_var = tk.BooleanVar(value=False)
        self.fix_units_var = tk.BooleanVar(value=True)
        self.fix_origins_var = tk.BooleanVar(value=True)
        self.status_var = tk.StringVar(value="")

        self._build_ui()
        self._apply_lang()
        self._drag_hook = _WinDragDropHook(
            self.root,
            lambda ps: self.queue.put(("drop", ps)),
            extra_widgets=[self.frm_targets, self.lbl_drop_hint, self.listbox, self.frm_log, self.log_box],
        )

        if initial_paths:
            self._add_paths(initial_paths)

        self.root.after(50, self._poll_queue)

    def _t(self, key: str, **kwargs) -> str:
        return tr(key, lang=self.lang, **kwargs)

    def _build_ui(self) -> None:
        pad = {"padx": 10, "pady": 5}

        # Top language switch bar
        hdr = ttk.Frame(self.root)
        hdr.pack(fill="x", padx=10, pady=(6, 0))
        self.btn_lang = ttk.Button(hdr, command=self._toggle_lang)
        self.btn_lang.pack(side="right")

        # 0. Conversion Mode Frame (Forward 90->91 vs Reverse 91->90)
        self.frm_mode = ttk.LabelFrame(self.root)
        self.frm_mode.pack(fill="x", **pad)
        self.rb_forward = ttk.Radiobutton(
            self.frm_mode, value="forward", variable=self.direction_var, command=self._apply_lang
        )
        self.rb_forward.pack(anchor="w", padx=8, pady=(4, 1))
        self.rb_reverse = ttk.Radiobutton(
            self.frm_mode, value="reverse", variable=self.direction_var, command=self._apply_lang
        )
        self.rb_reverse.pack(anchor="w", padx=8, pady=(1, 5))

        # 1. Game Data Frame
        self.frm_game = ttk.LabelFrame(self.root)
        self.frm_game.pack(fill="x", **pad)
        row1 = ttk.Frame(self.frm_game)
        row1.pack(fill="x", padx=8, pady=6)
        ttk.Entry(row1, textvariable=self.game_data_var).pack(side="left", fill="x", expand=True)
        self.btn_browse_gd = ttk.Button(row1, command=self._browse_game_data)
        self.btn_browse_gd.pack(side="left", padx=(6, 0))
        self.btn_snapshot = ttk.Button(row1, command=self._run_snapshot)
        self.btn_snapshot.pack(side="left", padx=(6, 0))

        row2 = ttk.Frame(self.frm_game)
        row2.pack(fill="x", padx=8, pady=(0, 6))
        self.lbl_old_bones = ttk.Label(row2)
        self.lbl_old_bones.pack(side="left")
        ttk.Entry(row2, textvariable=self.old_bones_var).pack(side="left", fill="x", expand=True, padx=6)
        self.btn_pick_bones = ttk.Button(row2, command=self._browse_old_bones)
        self.btn_pick_bones.pack(side="left")
        self.btn_clear_bones = ttk.Button(row2, command=lambda: self.old_bones_var.set(""))
        self.btn_clear_bones.pack(side="left", padx=(4, 0))

        # 2. Targets Frame (Drag & Drop target)
        self.frm_targets = ttk.LabelFrame(self.root)
        self.frm_targets.pack(fill="both", expand=False, **pad)

        self.lbl_drop_hint = tk.Label(self.frm_targets, bg="#eef4ff", fg="#1a4d8f", relief="groove", pady=8)
        self.lbl_drop_hint.pack(fill="x", padx=8, pady=(6, 4))

        list_frame = ttk.Frame(self.frm_targets)
        list_frame.pack(fill="x", padx=8)
        self.listbox = tk.Listbox(list_frame, height=6, selectmode=tk.EXTENDED)
        sb = ttk.Scrollbar(list_frame, orient="vertical", command=self.listbox.yview)
        self.listbox.configure(yscrollcommand=sb.set)
        self.listbox.pack(side="left", fill="x", expand=True)
        sb.pack(side="right", fill="y")

        btns = ttk.Frame(self.frm_targets)
        btns.pack(fill="x", padx=8, pady=6)
        self.btn_add_dir = ttk.Button(btns, command=self._add_folder)
        self.btn_add_dir.pack(side="left")
        self.btn_add_files = ttk.Button(btns, command=self._add_files)
        self.btn_add_files.pack(side="left", padx=6)
        self.btn_remove = ttk.Button(btns, command=self._remove_selected)
        self.btn_remove.pack(side="left")
        self.btn_clear_list = ttk.Button(btns, command=self._clear_targets)
        self.btn_clear_list.pack(side="left", padx=6)
        self.btn_open_backups = ttk.Button(btns, command=self._open_backups)
        self.btn_open_backups.pack(side="right")

        # 3. Options & Actions
        opt = ttk.Frame(self.root)
        opt.pack(fill="x", **pad)
        self.chk_dry = ttk.Checkbutton(opt, variable=self.dry_run_var)
        self.chk_dry.pack(side="left")
        self.chk_zip_ip = ttk.Checkbutton(opt, variable=self.zip_inplace_var)
        self.chk_zip_ip.pack(side="left", padx=12)
        self.chk_force = ttk.Checkbutton(opt, variable=self.force_custom_var)
        self.chk_force.pack(side="left")

        opt2 = ttk.Frame(self.root)
        opt2.pack(fill="x", padx=10, pady=(0, 4))
        self.chk_units = ttk.Checkbutton(opt2, variable=self.fix_units_var)
        self.chk_units.pack(side="left")
        self.chk_origins = ttk.Checkbutton(opt2, variable=self.fix_origins_var)
        self.chk_origins.pack(side="left", padx=12)

        act = ttk.Frame(self.root)
        act.pack(fill="x", padx=10, pady=2)
        self.btn_check = ttk.Button(act, command=lambda: self._start_fix(force_dry=True))
        self.btn_check.pack(side="left", ipadx=10, ipady=4)
        self.btn_fix = ttk.Button(act, command=lambda: self._start_fix(force_dry=False))
        self.btn_fix.pack(side="left", padx=10, ipadx=14, ipady=4)
        ttk.Label(act, textvariable=self.status_var).pack(side="right")

        # 4. Log Frame
        self.frm_log = ttk.LabelFrame(self.root)
        self.frm_log.pack(fill="both", expand=True, **pad)
        self.log_box = scrolledtext.ScrolledText(self.frm_log, wrap="word", state="disabled", font=("Consolas", 10))
        self.log_box.pack(fill="both", expand=True, padx=8, pady=6)

    def _is_reverse(self) -> bool:
        return self.direction_var.get() == "reverse"

    def _apply_lang(self) -> None:
        is_rev = self._is_reverse()
        self.root.title(self._t("gui.title"))
        self.btn_lang.configure(text=self._t("gui.lang_btn"))
        self.frm_mode.configure(text=self._t("gui.sec.mode"))
        self.rb_forward.configure(text=self._t("gui.mode_dir.forward"))
        self.rb_reverse.configure(text=self._t("gui.mode_dir.reverse"))
        self.frm_game.configure(text=self._t("gui.sec.game"))
        self.btn_browse_gd.configure(text=self._t("gui.btn.browse"))
        self.btn_snapshot.configure(text=self._t("gui.btn.snapshot"))
        self.lbl_old_bones.configure(text=self._t("gui.lbl.old_bones_rev" if is_rev else "gui.lbl.old_bones"))
        self.btn_pick_bones.configure(text=self._t("gui.btn.pick_file"))
        self.btn_clear_bones.configure(text=self._t("gui.btn.clear"))
        self.frm_targets.configure(text=self._t("gui.sec.targets"))
        self.lbl_drop_hint.configure(
            text=self._t("gui.drop_hint"),
            bg="#fff5e6" if is_rev else "#eef4ff",
            fg="#8a4b00" if is_rev else "#1a4d8f",
        )
        self.btn_add_dir.configure(text=self._t("gui.btn.add_dir"))
        self.btn_add_files.configure(text=self._t("gui.btn.add_files"))
        self.btn_remove.configure(text=self._t("gui.btn.remove"))
        self.btn_clear_list.configure(text=self._t("gui.btn.clear_list"))
        self.btn_open_backups.configure(text=self._t("gui.btn.open_backups"))
        self.chk_dry.configure(text=self._t("gui.chk.dry_run"))
        self.chk_zip_ip.configure(text=self._t("gui.chk.zip_inplace_rev" if is_rev else "gui.chk.zip_inplace"))
        self.chk_force.configure(text=self._t("gui.chk.force_custom"))
        self.chk_units.configure(text=self._t("gui.chk.fix_units_rev" if is_rev else "gui.chk.fix_units"))
        self.chk_origins.configure(text=self._t("gui.chk.fix_origins"))
        self.btn_check.configure(text=self._t("gui.btn.check"))
        self.btn_fix.configure(text=self._t("gui.btn.fix_rev" if is_rev else "gui.btn.fix"))
        self.frm_log.configure(text=self._t("gui.sec.log"))
        self.status_var.set(self._t(self.status_key))

    def _toggle_lang(self) -> None:
        self.lang = set_default_lang("en" if self.lang == "zh" else "zh")
        self._apply_lang()

    def _append_log(self, text: str) -> None:
        self.log_box.configure(state="normal")
        self.log_box.insert("end", text.rstrip() + "\n")
        self.log_box.see("end")
        self.log_box.configure(state="disabled")

    def _add_paths(self, paths: List[Path]) -> None:
        added = 0
        for p in paths:
            rp = Path(p).resolve()
            if rp.exists() and rp not in self.targets:
                self.targets.append(rp)
                self.listbox.insert("end", str(rp))
                added += 1
        if added:
            self._append_log(self._t("gui.log.added", added=added, total=len(self.targets)))

    def _add_folder(self) -> None:
        d = filedialog.askdirectory(title=self._t("gui.dlg.pick_mod_dir"))
        if d:
            self._add_paths([Path(d)])

    def _add_files(self) -> None:
        fs = filedialog.askopenfilenames(
            title=self._t("gui.dlg.pick_files"),
            filetypes=[("HD2 Mod / Patch", "*.zip;*.patch_*"), ("All files", "*.*")],
        )
        if fs:
            self._add_paths([Path(x) for x in fs])

    def _remove_selected(self) -> None:
        idxs = list(self.listbox.curselection())
        for idx in reversed(idxs):
            self.listbox.delete(idx)
            self.targets.pop(idx)

    def _clear_targets(self) -> None:
        self.listbox.delete(0, "end")
        self.targets.clear()

    def _browse_game_data(self) -> None:
        d = filedialog.askdirectory(title=self._t("gui.dlg.pick_game"))
        if d:
            found = find_game_data_dir(Path(d))
            self.game_data_var.set(str(found or d))

    def _browse_old_bones(self) -> None:
        key = "gui.dlg.pick_bones_rev" if self._is_reverse() else "gui.dlg.pick_bones"
        f = filedialog.askopenfilename(title=self._t(key))
        if f:
            self.old_bones_var.set(f)

    def _open_backups(self) -> None:
        bdir = TOOL_ROOT / "backups"
        bdir.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            os.startfile(str(bdir))

    def _set_busy(self, busy: bool, status_key: str) -> None:
        self.busy = busy
        self.status_key = status_key
        self.status_var.set(self._t(status_key))
        st = "disabled" if busy else "normal"
        self.btn_check.configure(state=st)
        self.btn_fix.configure(state=st)
        self.btn_snapshot.configure(state=st)

    def _run_snapshot(self) -> None:
        if self.busy:
            return
        gd_str = self.game_data_var.get().strip()
        if not gd_str:
            messagebox.showerror(self._t("gui.dlg.no_game_title"), self._t("gui.dlg.no_game_msg"))
            return
        lang = self.lang
        self._set_busy(True, "gui.status.snap_busy")
        self._append_log(self._t("gui.log.snap_hdr"))

        def _worker():
            try:
                gd = find_game_data_dir(Path(gd_str))
                if not gd:
                    raise RuntimeError(tr("gui.dlg.err_bad_game", lang=lang, p=gd_str))
                with GameIndex(gd, progress_cb=lambda m: self.queue.put(("log", m)), force_rebuild=True, lang=lang) as gi:
                    snaps = BoneSnapshotStore()
                    added, total = snaps.snapshot_from_game(gi)
                    self.queue.put(("log", tr("cli.snap_saved", lang=lang, added=added, total=total, path=snaps.path)))
                self.queue.put(("done", "gui.status.snap_done"))
            except Exception as exc:
                self.queue.put(("log", f"{tr('status.ERROR', lang=lang)} {exc}"))
                self.queue.put(("done", "gui.status.err"))

        threading.Thread(target=_worker, daemon=True).start()

    def _start_fix(self, force_dry: Optional[bool] = None) -> None:
        if self.busy:
            return
        if not self.targets:
            messagebox.showwarning(self._t("gui.dlg.no_targets_title"), self._t("gui.dlg.no_targets_msg"))
            return
        gd_str = self.game_data_var.get().strip()
        if not gd_str:
            messagebox.showerror(self._t("gui.dlg.no_game_title"), self._t("gui.dlg.no_game_msg"))
            return

        lang = self.lang
        is_rev = self._is_reverse()
        dry = self.dry_run_var.get() if force_dry is None else force_dry
        old_b = Path(self.old_bones_var.get().strip()) if self.old_bones_var.get().strip() else None
        zip_ip = self.zip_inplace_var.get()
        force_cb = self.force_custom_var.get()
        fix_u = self.fix_units_var.get()
        fix_o = self.fix_origins_var.get()
        targets_copy = list(self.targets)

        self._set_busy(True, "gui.status.work_busy")
        if dry:
            mode_key = "gui.mode.check_rev" if is_rev else "gui.mode.check"
        else:
            mode_key = "gui.mode.fix_rev" if is_rev else "gui.mode.fix"
        mode_lbl = tr(mode_key, lang=lang)
        from . import __version__
        self._append_log(tr("cli.version_banner", lang=lang, version=__version__))
        self._append_log(tr("gui.log.start", lang=lang, mode=mode_lbl, count=len(targets_copy)))

        def _worker():
            try:
                gd = find_game_data_dir(Path(gd_str))
                if not gd:
                    raise RuntimeError(tr("gui.dlg.err_bad_game", lang=lang, p=gd_str))
                with GameIndex(gd, progress_cb=lambda m: self.queue.put(("log", m)), lang=lang) as gi:
                    snaps = BoneSnapshotStore()
                    reports = fix_targets(
                        targets_copy,
                        gi,
                        snaps,
                        dry_run=dry,
                        old_bones_path=old_b,
                        force_custom_bones=force_cb,
                        fix_units=fix_u,
                        fix_origins=fix_o,
                        zip_in_place=zip_ip,
                        reverse=is_rev,
                        progress_cb=lambda m: self.queue.put(("log", m)),
                        lang=lang,
                    )
                self.queue.put(("log", tr("gui.log.summary_hdr", lang=lang)))
                for r in reports:
                    self.queue.put(("log", format_report(r, lang=lang)))
                self.queue.put(("done", "gui.status.check_done" if dry else "gui.status.fix_done"))
            except Exception as exc:
                self.queue.put(("log", f"{tr('status.ERROR', lang=lang)} {exc}"))
                self.queue.put(("done", "gui.status.err"))

        threading.Thread(target=_worker, daemon=True).start()

    def _poll_queue(self) -> None:
        while True:
            try:
                kind, payload = self.queue.get_nowait()
            except queue.Empty:
                break
            if kind == "log":
                self._append_log(payload)
            elif kind == "drop":
                self._add_paths(payload)
            elif kind == "done":
                self._set_busy(False, payload)
        self.root.after(50, self._poll_queue)

    def run(self) -> None:
        self.root.mainloop()


def launch_gui(
    initial_paths: Optional[List[Path]] = None,
    game_data: Optional[Path] = None,
    lang: Optional[str] = None,
    reverse: bool = False,
) -> None:
    AnimFixerGUI(initial_paths=initial_paths, game_data=game_data, lang=lang, reverse=reverse).run()

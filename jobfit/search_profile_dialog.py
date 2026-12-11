"""Edit the shared search settings from the desktop dashboard."""
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from .dashboard_resume import MASTER_NAME
from .search_profile import (
    SHARED_TEXT_LIMIT, WORK_MODES, SearchProfile, import_resume,
    load_search_profile, profile_path, resume_text, save_search_profile,
)

INPUTS = (
    ("target_titles", "Target job titles"),
    ("keywords", "Keywords to look for"),
    ("locations", "Preferred locations"),
    ("seniority", "Seniority terms in job titles"),
    ("exclude_keywords", "Keywords to exclude"),
)


def show_search_profile(parent, discovery, resume_folder):
    path = profile_path(discovery)
    master = Path(resume_folder) / MASTER_NAME
    load_error = ""
    try:
        current = load_search_profile(path) or SearchProfile()
    except (OSError, ValueError) as exc:
        current = SearchProfile()
        load_error = str(exc)

    window = tk.Toplevel(parent)
    window.title("JobFit Search Profile")
    window.transient(parent)
    window.grab_set()
    panel = ttk.Frame(window, padding=18)
    panel.pack(fill="both", expand=True)
    panel.columnconfigure(1, weight=1)
    ttk.Label(panel, text="Separate multiple entries with semicolons.").grid(
        row=0, column=0, columnspan=2, sticky="w", pady=(0, 8))
    if load_error:
        ttk.Label(panel, text=load_error, wraplength=610).grid(row=1, column=0, columnspan=2, sticky="w")

    entries = {}
    for row, (field, label) in enumerate(INPUTS, 2):
        value = tk.StringVar(window, "; ".join(getattr(current, field)))
        entries[field] = value
        ttk.Label(panel, text=label).grid(row=row, column=0, sticky="w", padx=(0, 10), pady=4)
        ttk.Entry(panel, textvariable=value, width=47).grid(row=row, column=1, sticky="ew")

    modes = {mode: tk.BooleanVar(window, mode in current.work_modes) for mode in WORK_MODES}
    ttk.Label(panel, text="Work modes").grid(row=7, column=0, sticky="w", pady=5)
    choices = ttk.Frame(panel)
    choices.grid(row=7, column=1, sticky="w")
    for mode, enabled in modes.items():
        ttk.Checkbutton(choices, text=mode.capitalize(), variable=enabled).pack(side="left", padx=(0, 9))

    resume_label = tk.StringVar(window, f"Saved locally as {MASTER_NAME}" if master.is_file() else "No resume imported")
    share = tk.BooleanVar(window, bool(current.resume_text))

    def choose_resume():
        selected = filedialog.askopenfilename(parent=window, title="Choose Word resume",
                                              filetypes=[("Word document", "*.docx")])
        if not selected:
            return
        if master.is_file() and Path(selected).resolve() != master.resolve():
            if not messagebox.askyesno("Replace preview resume?", "Replace the master resume in this JobFit folder?",
                                       parent=window):
                return
        try:
            import_resume(selected, master)
        except (OSError, ValueError) as exc:
            messagebox.showerror("Could not import resume", str(exc), parent=window)
            return
        resume_label.set(f"Saved locally as {MASTER_NAME}. Save the profile to update shared text.")

    def save():
        payload = {"schema_version": 1, **{key: value.get().split(";") for key, value in entries.items()}}
        payload["work_modes"] = [mode for mode, enabled in modes.items() if enabled.get()]
        try:
            if share.get():
                if not master.is_file():
                    raise ValueError("Import a Word resume before sharing its text.")
                payload["resume_text"] = resume_text(master)[:SHARED_TEXT_LIMIT]
            save_search_profile(path, SearchProfile.parse(payload))
        except (OSError, ValueError) as exc:
            messagebox.showerror("Could not save search profile", str(exc), parent=window)
            return
        window.destroy()

    ttk.Button(panel, text="Import Word resume", command=choose_resume).grid(row=8, column=0, sticky="w", pady=6)
    ttk.Label(panel, textvariable=resume_label, wraplength=365).grid(row=8, column=1, sticky="w")
    ttk.Checkbutton(panel, text="Include resume text in the shared Muse file", variable=share).grid(
        row=9, column=0, columnspan=2, sticky="w")
    ttk.Label(panel, text="Anyone who can read the shared file can see included resume text, including contact details.",
              wraplength=595).grid(row=10, column=0, columnspan=2, sticky="w", pady=(0, 6))
    ttk.Label(panel, text=str(path.resolve()), wraplength=595).grid(row=11, column=0, columnspan=2, sticky="w")
    buttons = ttk.Frame(panel)
    buttons.grid(row=12, column=0, columnspan=2, sticky="e", pady=(10, 0))
    ttk.Button(buttons, text="Cancel", command=window.destroy).pack(side="left", padx=(0, 8))
    ttk.Button(buttons, text="Save search profile", command=save).pack(side="left")

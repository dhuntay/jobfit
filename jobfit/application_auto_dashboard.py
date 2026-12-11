"""The unified JobFit dashboard, built on the existing Tkinter interface."""
import json
from pathlib import Path
from queue import Empty, SimpleQueue
import sqlite3
from threading import Thread
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from .application_agent import ApplicationLedger
from .dashboard_resume import MASTER_NAME, prepare_resume
from .job_dashboard_data import DashboardData, STATUSES, VIEWS, identity, visible_jobs
from .job_dashboard_scan import eastern, scan_status, scheduler_info
from .search_profile_dialog import show_search_profile

SCREENING = {"Any screening result": "Any screening result", "Shortlisted": "shortlist",
             "Location review": "review_location"}
SORTS = ("Relevance", "Newest first", "Employer A–Z")
DISCOVERY_AGES = {"Last 7 days": 7, "Last 14 days": 14, "Last 30 days": 30, "Any time": None}
COLUMNS = (
    ("Select", 55),
    ("Employer", 145), ("Job title", 245), ("Location", 150), ("Score", 64),
    ("Source", 112), ("Timestamp", 178), ("Discovered", 105), ("Application status", 130),
    ("Resume", 165),
)


def read_only_text(parent, height):
    frame = ttk.Frame(parent)
    text = tk.Text(frame, height=height, wrap="word", state="disabled", font=("Segoe UI", 10))
    scroll = ttk.Scrollbar(frame, command=text.yview)
    text.configure(yscrollcommand=scroll.set)
    text.pack(side="left", fill="both", expand=True)
    scroll.pack(side="right", fill="y")
    return frame, text


def put(widget, text):
    widget.configure(state="normal")
    widget.delete("1.0", "end")
    widget.insert("1.0", text)
    widget.configure(state="disabled")


def history_text(item):
    lines = [f"{item.label}  ·  {eastern(item.date)}"]
    if item.ledger:
        lines.append(f"{item.ledger.name} · Application {item.record_id}")
    if item.reason:
        lines.append(item.reason)
    labels = {
        "confirmation": "Confirmation", "confirmation_text": "Confirmation", "confirmation_url": "Evidence URL",
        "application_id": "Employer application ID", "evidence_reference": "Evidence reference",
        "artifact_sha256": "Artifact SHA-256", "resume_sha256": "Resume SHA-256", "resume_hash": "Resume SHA-256",
    }
    for key, label in labels.items():
        if item.receipt.get(key):
            lines.append(f"{label}: {item.receipt[key]}")
    if item.prepared:
        lines.append("Prepared resume available in Application history.")
    return "\n".join(lines)


def show_auto_apply(parent, path=None, *, discovery=None, ledger=None, archives=(), reports=None, resume_folder=None):
    # Keep the original dashboard function callable from older launchers.
    if ledger is None:
        folder = Path(path).parent if path else Path("data/applications")
        ledger = ApplicationLedger(folder / "phase4.sqlite3", read_only=True,
                                   external_registry=folder / "external-submissions.sqlite3")
        archives = [*folder.glob("phase4-demo-*/ledger.sqlite3"), folder / "phase4d-review.sqlite3",
                    folder / "phase4f-cresta.sqlite3"]
    discovery = Path(discovery or "data/discovery.sqlite3")
    reports = Path(reports or discovery.parent / "reports")
    data = DashboardData(discovery, ledger, archives, resume_folder=resume_folder)
    window = tk.Toplevel(parent) if parent is not None else tk.Tk()
    window.title("JobFit Search Profile Preview")
    window.geometry("1340x780")
    window.minsize(950, 660)

    panel = ttk.Frame(window, padding=(22, 16))
    panel.pack(fill="both", expand=True)
    header = ttk.Frame(panel)
    header.pack(fill="x")
    ttk.Label(header, text="JobFit", font=("Segoe UI", 24, "bold")).pack(side="left")
    overview, schedule, issues = (tk.StringVar(window) for _ in range(3))
    ttk.Label(panel, textvariable=overview, font=("Segoe UI", 10, "bold")).pack(anchor="w", pady=(8, 0))
    ttk.Label(panel, textvariable=schedule).pack(anchor="w")
    scan_bar = ttk.Frame(panel)
    scan_bar.pack(fill="x", pady=(2, 10))
    ttk.Label(scan_bar, textvariable=issues).pack(side="left")
    scan_button = ttk.Button(scan_bar, text="View discovery issues")
    scan_button.pack(side="left", padx=8)

    view = tk.StringVar(window, VIEWS[0])
    views = ttk.Frame(panel)
    views.pack(fill="x", pady=(0, 8))
    view_buttons = {}
    for name in VIEWS:
        button = ttk.Radiobutton(views, text=name, variable=view, value=name, style="Toolbutton")
        button.pack(side="left", padx=(0, 5))
        view_buttons[name] = button
    age = tk.StringVar(window, next(iter(DISCOVERY_AGES)))
    age_picker = ttk.Combobox(views, textvariable=age, values=list(DISCOVERY_AGES), state="readonly", width=13)
    age_picker.pack(side="right")
    ttk.Label(views, text="Untracked discoveries").pack(side="right", padx=(0, 6))

    search, screening, sort = (tk.StringVar(window, value) for value in ("", next(iter(SCREENING)), SORTS[0]))
    controls = ttk.Frame(panel)
    controls.pack(fill="x", pady=(0, 8))
    ttk.Label(controls, text="Search").pack(side="left")
    search_box = ttk.Entry(controls, textvariable=search, width=32)
    search_box.pack(side="left", padx=(6, 16))
    ttk.Label(controls, text="Screening").pack(side="left")
    ttk.Combobox(controls, textvariable=screening, values=list(SCREENING), state="readonly", width=20).pack(
        side="left", padx=(6, 16))
    ttk.Label(controls, text="Sort by").pack(side="left")
    ttk.Combobox(controls, textvariable=sort, values=SORTS, state="readonly", width=14).pack(side="left", padx=6)
    count = tk.StringVar(window)
    ttk.Label(controls, textvariable=count).pack(side="right")

    table = ttk.Frame(panel)
    table.pack(fill="both", expand=True)
    table.rowconfigure(0, weight=1)
    table.columnconfigure(0, weight=1)
    tree = ttk.Treeview(table, columns=[label for label, _ in COLUMNS], show="headings", selectmode="browse",
                        height=10)
    for label, width in COLUMNS:
        tree.heading(label, text=label)
        tree.column(label, width=width, minwidth=55, anchor="center" if label in ("Select", "Score") else "w",
                    stretch=label != "Select")
    vertical = ttk.Scrollbar(table, command=tree.yview)
    horizontal = ttk.Scrollbar(table, orient="horizontal", command=tree.xview)
    tree.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
    tree.grid(row=0, column=0, sticky="nsew")
    resume_actions = tk.Menu(window, tearoff=False)
    vertical.grid(row=0, column=1, sticky="ns")
    horizontal.grid(row=1, column=0, sticky="ew")

    actions = ttk.Frame(panel)
    actions.pack(fill="x", pady=(12, 8))
    apply_button = ttk.Button(actions, text="Manual Apply")
    apply_button.pack(side="left")
    listing_button = ttk.Button(actions, text="Open listing")
    listing_button.pack(side="left", padx=(8, 0))
    link_button = ttk.Button(actions, text="Add employer link")
    link_button.pack(side="left", padx=(8, 0))
    update_button = ttk.Button(actions, text="Update status / notes")
    update_button.pack(side="left", padx=8)
    history_button = ttk.Button(actions, text="Application history")
    history_button.pack(side="left")
    bulk_button = ttk.Button(actions, text="Mark checked as applied")
    bulk_button.pack(side="left", padx=(16, 0))
    detail_frame, details = read_only_text(panel, 9)
    detail_frame.pack(fill="both", expand=True)
    feedback = tk.StringVar(window)
    ttk.Label(panel, textvariable=feedback, wraplength=890).pack(anchor="w", pady=(6, 0))

    jobs, row_keys, failures, task_results = {}, {}, [], SimpleQueue()
    resume_results = SimpleQueue()
    resume_pending = False
    checked = set()
    task_info, task_error = {}, "Checking Windows Task Scheduler…"
    load_errors, history_ok = [], True

    def selected():
        selection = tree.selection()
        return jobs.get(row_keys[selection[0]]) if selection and selection[0] in row_keys else None

    def update_bulk_button():
        bulk_button.configure(text=f"Mark {len(checked)} checked as applied" if checked else "Mark checked as applied",
                              state="normal" if checked and history_ok else "disabled")

    def toggle_checked(row):
        job = jobs.get(row_keys.get(row))
        if job is None or job.status == "Applied":
            return
        tree.selection_set(row)
        tree.focus(row)
        tree.focus_set()
        if job.key in checked:
            checked.remove(job.key)
            tree.set(row, "Select", "☐")
        else:
            checked.add(job.key)
            tree.set(row, "Select", "☑")
        update_bulk_button()
        return "break"

    def click_cell(event, *, replace_resume=False):
        if tree.identify_region(event.x, event.y) != "cell":
            return
        column = tree.identify_column(event.x)
        row = tree.identify_row(event.y)
        if column == "#1" and not replace_resume:
            return toggle_checked(row)
        if column == f"#{len(COLUMNS)}" and row in row_keys:
            tree.selection_set(row)
            tree.focus(row)
            job = jobs[row_keys[row]]
            if replace_resume:
                resume_menu(event, job)
            elif job.resume_path:
                safe(lambda: data.open_resume_directory(job))
            else:
                safe(lambda: review_resume(job))
            return "break"

    def display(_event=None):
        job = selected()
        apply_button.configure(state="normal" if job and history_ok and not job.apply_block else "disabled")
        listing_button.configure(state="normal" if job and identity(job.listing_url) else "disabled")
        link_button.configure(state="normal" if job and history_ok and not job.excluded and not job.apply_url
                              and identity(job.listing_url) and job.employer else "disabled")
        update_button.configure(state="normal" if job and history_ok else "disabled")
        history_button.configure(state="normal" if job and (job.history or job.tracking) else "disabled")
        update_bulk_button()
        if not job:
            put(details, "Select a job to review screening details and application history.")
            return
        eligibility = job.eligibility()
        applied = f"Applied  {eastern(job.applied_at)}" if job.applied_at else ""
        changed = f"Updated  {eastern(job.tracking.get('changed_at'))}" if job.tracking else ""
        dates = "  ·  ".join(line for line in (applied, changed) if line)
        lines = [f"{job.title}  ·  {job.employer}", dates, job.reason]
        if job.tracking.get("applied_at") and not any(item.confirmed for item in job.history):
            lines.append("Application status recorded manually.")
        if job.screening == "review_location":
            lines.append("Verify the location before applying.")
        lines.extend(f"{flag.label}\n{flag.excerpt}" for flag in eligibility)
        if job.listing_url and job.listing_url != job.apply_url:
            lines.append(f"Source listing\n{job.listing_url}")
        if job.apply_url:
            lines.append(f"Employer link\n{job.apply_url}")
        if job.apply_block:
            lines.append(job.apply_block)
        if job.tracking.get("notes"):
            lines.append(f"Notes\n{job.tracking['notes']}")
        if job.resume_path:
            lines.append(f"Resume\n{data.resume_folder / job.resume_path}")
        lines.extend(item.label for item in job.history)
        put(details, "\n\n".join(dict.fromkeys(line for line in lines if line)))

    def render(*_, keep=None):
        current = selected()
        key = keep or (current.key if current else None)
        position = tree.yview()[0]
        current_view = view.get()
        age_picker.configure(state="readonly" if current_view == "To Apply" else "disabled")
        items = visible_jobs(jobs.values(), current_view, search.get(), SCREENING[screening.get()], sort.get(),
                             maximum_age_days=DISCOVERY_AGES[age.get()])
        checked.intersection_update(job.key for job in items if job.status != "Applied")
        totals = {name: sum(job.status == name or name == "All Jobs" for job in jobs.values()) for name in VIEWS}
        for name, button in view_buttons.items():
            button.configure(text=f"{name}  {totals[name]}")
        tree.delete(*tree.get_children())
        row_keys.clear()
        for index, job in enumerate(items):
            row = str(index)
            row_keys[row] = job.key
            checkbox = "" if job.status == "Applied" else ("☑" if job.key in checked else "☐")
            tree.insert("", "end", iid=row, values=(checkbox, job.employer or "—", job.title, job.location or "—",
                                                    "—" if job.score is None else job.score,
                                                    job.source or "—", eastern(job.listing_timestamp),
                                                    eastern(job.discovered, date_only=True), job.status,
                                                    ("Base resume" if job.resume_path == MASTER_NAME
                                                     else Path(job.resume_path).name) if job.resume_path
                                                    else "Review resume"))
            if job.key == key:
                tree.selection_set(row)
                tree.focus(row)
        tree.yview_moveto(position if key else 0)
        if tree.selection():
            tree.see(tree.selection()[0])
        count.set(f"{len(items)} of {totals[current_view]} shown" if len(items) != totals[current_view]
                  else f"{len(items)} {'job' if len(items) == 1 else 'jobs'}")
        display()

    def refresh_scan():
        nonlocal task_info, task_error
        try:
            task_info, task_error = task_results.get_nowait()
        except Empty:
            pass
        latest, next_run, scan_failures = scan_status(reports, task_info, task_error)
        failures[:] = scan_failures
        overview.set(latest)
        schedule.set(next_run)
        issues.set(f"{len(failures)} discovery or schedule {'notice' if len(failures) == 1 else 'notices'}"
                   if failures else "No known discovery issues")
        scan_button.configure(state="normal" if failures else "disabled")

    def query_schedule():
        Thread(target=lambda: task_results.put(scheduler_info()), daemon=True).start()
        window.after(60000, query_schedule)

    def refresh(keep=None):
        nonlocal jobs, load_errors, history_ok
        latest, load_errors, history_ok = data.load()
        current = selected()
        if latest != jobs or keep or (view.get() == "To Apply" and DISCOVERY_AGES[age.get()] is not None):
            jobs = latest
            render(keep=keep or (current.key if current else None))
        else:
            display()
        if not resume_pending:
            feedback.set(" ".join(load_errors))
        refresh_scan()

    def poll():
        refresh()
        window.after(20000, poll)

    def apply():
        job = selected()
        if job:
            data.open_application(job.key)
            feedback.set("Posting opened. Update its status after you apply.")

    def choose_resume(job):
        data.resume_folder.mkdir(parents=True, exist_ok=True)
        path = filedialog.askopenfilename(parent=window, title="Choose a resume for this job",
                                          initialdir=str(data.resume_folder),
                                          filetypes=[("Resume files", ("*.docx", "*.pdf"))])
        if path:
            data.link_resume(job.key, path)
            refresh(keep=job.key)
            feedback.set("Resume linked. Click its filename to open the folder, or right-click for more options.")

    def review_resume(job, *, cover_letter=False):
        nonlocal resume_pending
        if resume_pending:
            feedback.set("Reviewing a resume with local Ollama. Please wait for it to finish.")
            return
        latest, _, available = data.load()
        current = latest.get(job.key)
        if not available or current is None:
            raise ValueError("The job or its tracking data is unavailable. Refresh and try again.")
        resume_pending = True
        feedback.set(f"Reviewing resume for {current.title} with local Ollama…")

        def worker():
            try:
                result = prepare_resume(current, data.resume_folder, include_cover_letter=cover_letter, use_ai=True)
            except Exception as exc:
                resume_results.put((current, None, str(exc)))
            else:
                resume_results.put((current, result, ""))

        Thread(target=worker, daemon=True).start()

    def finish_resume():
        nonlocal resume_pending
        try:
            original, result, error = resume_results.get_nowait()
        except Empty:
            return
        resume_pending = False
        if result is None:
            feedback.set(error or "Resume review could not finish.")
            raise ValueError(feedback.get())
        current = data.load()[0].get(original.key)
        if (current is None or current.resume_path != original.resume_path
                or current.description != original.description):
            raise ValueError("This job or its resume link changed during review. Review it again to update the link.")
        data.link_resume(original.key, result.resume)
        refresh()
        feedback.set(result.message)
        target = result.cover_letter or result.resume
        data._open_resume_path(target.parent)

    def resume_menu(event, job):
        resume_actions.delete(0, "end")
        resume_actions.add_command(label="Review against current base resume",
                                   command=lambda: safe(lambda: review_resume(job)))
        resume_actions.add_command(label="Review and draft cover letter",
                                   command=lambda: safe(lambda: review_resume(job, cover_letter=True)))
        resume_actions.add_command(label="Use base resume",
                                   command=lambda: safe(lambda: use_base_resume(job)))
        if job.resume_path:
            resume_actions.add_command(label="Open resume file", command=lambda: safe(lambda: data.open_resume(job)))
        resume_actions.add_command(label="Link an existing resume", command=lambda: safe(lambda: choose_resume(job)))
        try:
            resume_actions.tk_popup(event.x_root, event.y_root)
        finally:
            resume_actions.grab_release()

    def use_base_resume(job):
        data.link_resume(job.key, data.resume_folder / MASTER_NAME)
        refresh(keep=job.key)
        data._open_resume_path(data.resume_folder)

    def mark_checked_applied():
        if not checked:
            return
        latest, _, available = data.load()
        if not available or not checked.issubset(latest):
            raise ValueError("Some checked jobs or their history are unavailable. Refresh and try again.")
        marked = data.tracking.mark_applied(latest[key] for key in sorted(checked))
        checked.clear()
        refresh()
        feedback.set(f"Marked {marked} {'job' if marked == 1 else 'jobs'} as applied. See the Applied tab."
                     if marked else "The checked jobs are already in the Applied tab.")

    def update():
        job = selected()
        if not job:
            return
        dialog = tk.Toplevel(window)
        dialog.title("Update job status")
        dialog.transient(window)
        form = ttk.Frame(dialog, padding=16)
        form.pack(fill="both", expand=True)
        ttk.Label(form, text=job.title, font=("Segoe UI", 11, "bold"), wraplength=440).pack(anchor="w")
        ttk.Label(form, text=job.employer).pack(anchor="w", pady=(0, 10))
        status = tk.StringVar(dialog, job.status)
        ttk.Label(form, text="Status").pack(anchor="w")
        allowed = STATUSES if not any(item.duplicate_hold for item in job.history) else STATUSES[1:]
        ttk.Combobox(form, textvariable=status, state="readonly", values=allowed).pack(anchor="w", pady=(2, 10))
        ttk.Label(form, text="Notes (optional)").pack(anchor="w")
        notes = tk.Text(form, height=6, width=53, wrap="word", font=("Segoe UI", 10))
        notes.insert("1.0", job.tracking.get("notes", ""))
        notes.pack(fill="both", expand=True, pady=(2, 10))

        def save():
            latest, _, available = data.load()
            current = latest.get(job.key)
            if not available or current is None:
                raise ValueError("The job or its history is unavailable. Refresh and try again.")
            if current.tracking != job.tracking:
                raise ValueError("This job changed in another window. Reopen the status editor to see the latest notes.")
            if current.applied_at and status.get() == "To Apply":
                if not messagebox.askyesno("Reset status", "Clear the recorded manual application date?",
                                           parent=dialog):
                    return
            data.tracking.save(current, status.get(), notes.get("1.0", "end-1c"))
            dialog.destroy()
            refresh()

        bar = ttk.Frame(form)
        bar.pack(fill="x")
        ttk.Button(bar, text="Cancel", command=dialog.destroy).pack(side="right", padx=(6, 0))
        ttk.Button(bar, text="Save", command=lambda: safe(save, dialog)).pack(side="right")
        dialog.grab_set()

    def add_job(existing=None):
        dialog = tk.Toplevel(window)
        dialog.title("Add employer link" if existing else "Add job")
        dialog.transient(window)
        form = ttk.Frame(dialog, padding=16)
        form.pack(fill="both", expand=True)
        entries = {}
        initial = {
            "source_url": existing.listing_url if existing else "",
            "employer": existing.employer if existing else "",
            "title": existing.title if existing else "",
            "location": existing.location if existing else "",
            "employer_url": "",
        }
        for field, label in (
            ("source_url", "Listing link"),
            ("employer", "Employer"),
            ("title", "Job title"),
            ("location", "Location (optional)"),
            ("employer_url", "Original employer link" if existing else "Original employer link (optional)"),
        ):
            ttk.Label(form, text=label).pack(anchor="w")
            entry = ttk.Entry(form, width=69)
            entry.insert(0, initial[field])
            if existing and field != "employer_url":
                entry.configure(state="readonly")
            entry.pack(fill="x", pady=(2, 8))
            entries[field] = entry
        status = tk.StringVar(dialog, existing.status if existing else "To Apply")
        notes = None
        if not existing:
            ttk.Label(form, text="Status").pack(anchor="w")
            ttk.Combobox(form, textvariable=status, state="readonly", values=STATUSES).pack(anchor="w", pady=(2, 8))
            ttk.Label(form, text="Notes (optional)").pack(anchor="w")
            notes = tk.Text(form, height=4, width=53, wrap="word")
            notes.pack(fill="both", expand=True, pady=(2, 8))

        def save():
            values = {field: entry.get() for field, entry in entries.items()}
            if existing and not values["employer_url"].strip():
                raise ValueError("Paste the original employer link.")
            note = notes.get("1.0", "end-1c") if notes else ""
            key = data.add_manual(**values, status=status.get(), notes=note)
            saved_status = status.get()
            dialog.destroy()
            if not existing:
                search.set("")
                screening.set(next(iter(SCREENING)))
                view.set(saved_status)
            refresh(keep=key)
            feedback.set("Employer link saved." if existing else "Job saved.")

        bar = ttk.Frame(form)
        bar.pack(fill="x")
        ttk.Button(bar, text="Cancel", command=dialog.destroy).pack(side="right", padx=(6, 0))
        ttk.Button(bar, text="Save", command=lambda: safe(save, dialog)).pack(side="right")
        dialog.grab_set()
        entries["employer_url" if existing else "source_url"].focus_set()

    def history():
        job = selected()
        if not job:
            return
        dialog = tk.Toplevel(window)
        dialog.title(f"Application history · {job.title}")
        dialog.geometry("780x540")
        tabs = ttk.Notebook(dialog)
        tabs.pack(fill="both", expand=True, padx=12, pady=12)
        events = data.tracking.events(job.key) if job.tracking else []
        if events:
            frame, body = read_only_text(tabs, 12)
            tabs.add(frame, text="Manual tracking")
            put(body, "\n\n".join(f"{eastern(event['changed_at'])}  ·  {event['status']}\n{event['notes']}"
                                  for event in events))
        for index, item in enumerate(job.history, 1):
            tab = ttk.Frame(tabs, padding=8)
            tabs.add(tab, text=f"Record {index}")
            frame, body = read_only_text(tab, 12)
            frame.pack(fill="both", expand=True)
            record = (ApplicationLedger(item.ledger, read_only=True).view(item.record_id)
                      if item.ledger else {})
            reasons = record.get("reasons")
            lines = [history_text(item), *(decode_reasons(reasons))]
            lines.extend(f"{eastern(event['at'])}  ·  {event['note']}" for event in record.get("events", []))
            put(body, "\n\n".join(lines))
            if item.prepared:
                def show_resume(item=item):
                    prepared = ApplicationLedger(item.ledger, read_only=True).view(item.record_id, private=True)
                    resume = prepared.get("prepared", {}).get("resume") or {}
                    info = "\n".join(f"{label}: {resume[key]}" for key, label in (
                        ("path", "File"), ("sha256", "SHA-256"), ("validation", "Validation")) if resume.get(key))
                    messagebox.showinfo("Prepared resume", info or "No resume selected.", parent=dialog)
                ttk.Button(tab, text="Show prepared resume", command=lambda action=show_resume: safe(action, dialog)
                           ).pack(anchor="w", pady=(6, 0))

    def safe(action, parent=None):
        try:
            action()
        except (OSError, sqlite3.Error, ValueError) as exc:
            messagebox.showerror("JobFit", str(exc), parent=parent or window)

    ttk.Button(header, text="Refresh", command=lambda: safe(refresh)).pack(side="right")
    ttk.Button(header, text="Add job", command=lambda: safe(add_job)).pack(side="right", padx=(0, 8))
    ttk.Button(header, text="Search Profile", command=lambda: show_search_profile(window, discovery, data.resume_folder)
               ).pack(side="right", padx=(0, 8))
    scan_button.configure(command=lambda: messagebox.showinfo("Discovery issues", "\n\n".join(failures),
                                                                parent=window))
    apply_button.configure(command=lambda: safe(apply))
    listing_button.configure(command=lambda: safe(lambda: data.open_listing(selected().key)) if selected() else None)
    link_button.configure(command=lambda: safe(lambda: add_job(selected())) if selected() else None)
    update_button.configure(command=lambda: safe(update))
    history_button.configure(command=lambda: safe(history))
    bulk_button.configure(command=lambda: safe(mark_checked_applied))
    for variable in (search, screening, sort, view, age):
        variable.trace_add("write", render)
    tree.bind("<<TreeviewSelect>>", display)
    tree.bind("<Button-1>", click_cell)
    tree.bind("<Button-3>", lambda event: click_cell(event, replace_resume=True))
    tree.bind("<space>", lambda _: toggle_checked(tree.focus()))
    query_schedule()

    def poll_schedule():
        refresh_scan()
        safe(finish_resume)
        window.after(1000, poll_schedule)

    render()
    poll()
    poll_schedule()
    if parent is None:
        window.mainloop()
    return window


def decode_reasons(value):
    try:
        result = json.loads(value or "[]")
        return result if isinstance(result, list) and all(isinstance(item, str) for item in result) else []
    except ValueError:
        return []

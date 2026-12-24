"""The desktop annotation activity dashboard."""

import threading
import tkinter as tk
from datetime import datetime
from tkinter import ttk

class AnnotationActivityView(tk.Frame):
    def __init__(self, app, parent):
        super().__init__(parent, bg=app.C_APP_BG)
        self.app = app
        self.selection = tk.StringVar()
        self.assignment_choices = {}
        self.followed_assignment = None
        self.scope = None
        self.loading = False
        self.rendered = {}

        toolbar = tk.Frame(self, bg=app.C_APP_BG)
        toolbar.pack(fill="x", pady=(0, 10))
        tk.Label(toolbar, text="Assignment", font=app.font_body, bg=app.C_APP_BG,
                 fg=app.C_TEXT_PRIMARY).pack(side="left", padx=(0, 8))
        self.assignments = ttk.Combobox(toolbar, textvariable=self.selection, state="readonly", width=43)
        self.assignments.pack(side="left")
        self.assignments.bind("<<ComboboxSelected>>", lambda _event: self.refresh())
        self.identity = tk.Label(toolbar, bg=app.C_APP_BG, fg=app.C_TEXT_PRIMARY, font=app.font_body)
        self.identity.pack(side="left", padx=12)

        metrics = tk.Frame(self, bg=app.C_APP_BG)
        metrics.pack(fill="x", pady=(0, 10))
        labels = ("Allocated images", "Unique images with JSON activity", "JSON files created",
                  "JSON files modified", "Annotation-ready images", "Submitted images",
                  "Pending validation", "Validated images", "Re-annotation pending", "Original images remaining")
        self.metrics = {}
        for index, label in enumerate(labels):
            column = index % 5
            metrics.columnconfigure(column, weight=1, uniform="activity_metrics")
            tile = tk.Frame(metrics, bg=app.C_CARD_BG, highlightthickness=1, highlightbackground=app.C_CARD_BORDER)
            tile.grid(row=index // 5, column=column, sticky="nsew", padx=3, pady=3)
            value = tk.Label(tile, text="—", font=app.font_heading, bg=app.C_CARD_BG, fg=app.C_TEXT_PRIMARY)
            value.pack(anchor="w", padx=10, pady=(7, 0))
            tk.Label(tile, text=label, wraplength=147, justify="left", anchor="w",
                     font=("Helvetica", 9), fg=app.C_TEXT_PRIMARY, bg=app.C_CARD_BG).pack(
                         fill="x", padx=10, pady=(0, 7))
            self.metrics[label] = value

        self.sync = tk.Label(self, anchor="w", justify="left", bg=app.C_APP_BG, fg=app.C_TEXT_PRIMARY, font=app.font_body)
        self.sync.pack(fill="x", pady=(0, 6))
        filters = tk.Frame(self, bg=app.C_APP_BG)
        filters.pack(fill="x", pady=(0, 6))
        self.queue_only = tk.BooleanVar()
        ttk.Checkbutton(filters, text="Re-annotation queue", variable=self.queue_only,
                        command=self.refresh).pack(side="left")
        self.details = tk.Label(filters, bg=app.C_APP_BG, fg=app.C_TEXT_PRIMARY, anchor="w",
                                font=app.font_body)
        self.details.pack(side="left", fill="x", expand=True, padx=12)
        self.reasons = {}
        table = tk.Frame(self, bg=app.C_CARD_BG)
        table.pack(fill="both", expand=True)
        headings = ("Image", "JSON status", "Workflow status", "Version", "Last modified", "Sync status")
        self.tree = ttk.Treeview(table, columns=headings, show="headings")
        for label, width in zip(headings, (155, 170, 225, 65, 158, 95)):
            self.tree.heading(label, text=label)
            self.tree.column(label, width=width, minwidth=55, stretch=label in {"Image", "Workflow status"})
        scroll = ttk.Scrollbar(table, orient="vertical", command=self.tree.yview)
        horizontal = ttk.Scrollbar(table, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=scroll.set, xscrollcommand=horizontal.set)
        horizontal.pack(side="bottom", fill="x")
        scroll.pack(side="right", fill="y")
        self.tree.pack(side="left", fill="both", expand=True)
        self.tree.bind("<<TreeviewSelect>>", self.show_reason)

    def show_reason(self, _event=None):
        selection = self.tree.selection()
        self.details.configure(text=self.reasons.get(selection[0], "") if selection else "")

    @staticmethod
    def display_time(value):
        if not value:
            return "—"
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone().strftime("%d %b %Y %H:%M:%S")

    def refresh(self):
        app = self.app
        agent = app.agent
        if self.loading or not agent or not agent.client.token:
            return
        self.loading = True
        scope = agent.activity_scope
        active = (app.selected_assignment or {}).get("id") or agent.display_assignment_id
        if scope != self.scope or active != self.followed_assignment:
            self.scope = scope
            self.followed_assignment = active
            self.selection.set("")
        selected = self.assignment_choices.get(self.selection.get(), active)
        datasets = app.datasets_lookup.copy()

        def read():
            try:
                assignments = agent.activity.assignments(scope)
                by_id = {assignment["assignment_id"]: assignment for assignment in assignments}
                assignment = by_id.get(selected) or next(iter(by_id.values()), None)
                aid = assignment["assignment_id"] if assignment else None
                rows = agent.activity.dashboard(scope, aid) if aid else []
                report = agent.review.summary(scope, aid) if aid else None
                app.safe_after(0, self.render, agent, scope, assignments, assignment, rows, datasets, report)
            except Exception:
                app.safe_after(0, self.loading_failed)

        threading.Thread(target=read, daemon=True).start()

    def loading_failed(self):
        self.loading = False
        self.sync.configure(text="Activity history is temporarily unavailable.")

    def render(self, agent, scope, assignments, assignment, rows, datasets, report):
        self.loading = False
        if agent is not self.app.agent or not agent.client.token or scope != agent.activity_scope:
            return
        self.assignment_choices = {}
        active_label = ""
        for item in assignments:
            aid, pid = item["assignment_id"], item["project_id"]
            dataset = datasets.get(pid, {})
            label = f"#{aid} · {dataset.get('title') or dataset.get('name') or f'Project #{pid}'}"
            self.assignment_choices[label] = aid
            if assignment and aid == assignment["assignment_id"]:
                active_label = label
        self.assignments.configure(values=tuple(self.assignment_choices))
        self.selection.set(active_label)
        self.identity.configure(text=f"Annotator  {agent.saved_username or '—'}")
        progress = agent.progress_for(assignment["assignment_id"], scope) if assignment else None
        # Lifetime/current membership come from the backend, never local file counts.
        metadata = agent.assignment_metadata.get((scope, assignment["assignment_id"]), {}) if assignment else {}
        values = (
            progress["assigned_current_count"] if progress else "unknown",
            sum(bool(row["version"]) for row in rows),
            sum(bool(row["created"]) for row in rows), sum(bool(row["updated"]) for row in rows),
            sum(bool(row["ready"]) and row["workflow"] != "REJECTED" for row in rows),
            progress["lifetime_submitted_count"] if progress else "unknown",
            metadata.get("pending_review_count", "unknown"),
            metadata.get("accepted_count", "unknown"),
            progress["rework_remaining_count"] if progress else "unknown",
            progress["original_remaining_count"] if progress else "unknown",
        )
        for metric, value in zip(self.metrics.values(), values):
            metric.configure(text=str(value) if assignment else "—")
        last_activity = max((row["last_activity"] or "" for row in rows), default="")
        last_sync = max((row["last_sync"] or "" for row in rows), default="")
        pending = sum(row["pending"] or 0 for row in rows)
        errors = sum(row["errors"] or 0 for row in rows)
        saves = sum(row["updated"] or 0 for row in rows)
        summary = (
            f"Last annotation activity  {self.display_time(last_activity)}"
            f"     Last successful sync  {self.display_time(last_sync)}\n"
            f"Pending sync events  {pending}     Modification events  {saves}"
        )
        if progress and progress["history_coverage"] == "partial":
            summary += f"\nHistory incomplete: {progress['history_unknown_count']} images lack submission evidence."
        if progress and progress["status_inconsistent"]:
            summary += "\nAssignment status conflict: contact your supervisor; local work is retained."
        if errors:
            summary += f"     Rejected sync events  {errors}"
        if agent.activity_service.status:
            summary += f"     {agent.activity_service.status}"
        if report:
            summary += (
                f'\nThis device today: {report["reviewed"]} checked · {report["edited"]} labels changed or added'
                f' · {report["unchanged"]} accepted as-is · {report["submitted"]} submitted for validation'
            )
        self.sync.configure(text=summary if assignment else "Download an assignment to begin tracking annotation activity.")

        current = {}
        self.reasons = {}
        for row in rows:
            if self.queue_only.get() and row["workflow"] not in {"REJECTED", "REANNOTATION_IN_PROGRESS"}:
                continue
            key = f'{row["assignment_id"]}-{row["image_id"]}'
            self.reasons[key] = row["rejection_reason"] or ""
            workflow = row["workflow"]
            if workflow == "NOT_STARTED" and (row["present"] or row["version"]):
                workflow = "IN_PROGRESS"
            current[key] = (
                row["relative_path"], row["json_status"], workflow, row["version"] or "—",
                self.display_time(row["last_modified_at"]), row["sync_status"],
            )
        for key in self.rendered.keys() - current.keys():
            self.tree.delete(key)
        for key, values in current.items():
            if key not in self.rendered:
                self.tree.insert("", "end", iid=key, values=values)
            elif self.rendered[key] != values:
                self.tree.item(key, values=values)
        self.rendered = current
        self.show_reason()

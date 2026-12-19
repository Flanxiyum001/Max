# mypy: ignore-errors
"""Local-only, explicitly opened App Guide dialog."""

from __future__ import annotations

import time

from PySide6.QtCore import QObject, QRunnable, Qt, QThreadPool, Signal, Slot
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
)

from max_core.native_desktop.windows_app_guide import guidance_prompt, label, query


class _Result(QObject):
    done = Signal(str, object)


class _Job(QRunnable):
    def __init__(self, operation, run):
        super().__init__()
        self.operation = operation
        self.work = run
        self.signals = _Result()

    def run(self):
        try:
            value = self.work()
        except Exception:
            value = None
        self.signals.done.emit(self.operation, value)


class AppGuideDialog(QDialog):
    def __init__(self, parent, ask_local):
        super().__init__(parent)
        self.setWindowTitle("MAX · Windows App Guide")
        self.resize(540, 500)
        self._ask_local = ask_local
        self._job = None
        self._windows = []
        self._snapshot = None
        self._snapshot_at = 0.0
        layout = QVBoxLayout(self)
        intro = QLabel("Choose one app, then read its named controls. No screenshots or recording.")
        intro.setWordWrap(True)
        layout.addWidget(intro)
        self.windows = QComboBox()
        self.windows.currentIndexChanged.connect(self._clear_controls)
        layout.addWidget(self.windows)
        self.controls = QListWidget()
        self.controls.currentRowChanged.connect(self._sync)
        layout.addWidget(self.controls)
        self.question = QLineEdit()
        self.question.setMaxLength(400)
        self.question.setPlaceholderText("Ask where to go next (local model only)")
        self.question.textChanged.connect(self._sync)
        layout.addWidget(self.question)
        self.result = QPlainTextEdit()
        self.result.setReadOnly(True)
        self.result.setMaximumHeight(120)
        layout.addWidget(self.result)
        self.buttons = {}
        for name, text, slot in (
            ("refresh", "Find open apps", self._refresh),
            ("inspect", "Read selected app", self._inspect),
            ("guide", "Ask MAX for guidance", self._guide),
            ("invoke", "Activate selected button…", self._invoke),
        ):
            button = QPushButton(text)
            button.clicked.connect(slot)
            layout.addWidget(button)
            self.buttons[name] = button
        # Differentiate a deliberately opened dialog from background activity.
        self._sync()

    def _clear_controls(self):
        self._snapshot = None
        self.controls.clear()
        self.result.clear()
        self._sync()

    def _sync(self):
        if not hasattr(self, "buttons"):
            return
        idle = self._job is None
        row = self.controls.currentRow()
        controls = self._snapshot["controls"] if self._snapshot else []
        self.windows.setEnabled(idle)
        self.buttons["refresh"].setEnabled(idle)
        self.buttons["inspect"].setEnabled(idle and self.windows.currentIndex() >= 0)
        self.buttons["guide"].setEnabled(idle and bool(controls and self.question.text().strip()))
        self.buttons["invoke"].setEnabled(
            idle and 0 <= row < len(controls) and controls[row]["invokable"]
        )

    def _start(self, operation, run):
        if self._job is not None:
            return
        self.result.setPlainText("Working locally…")
        self._job = _Job(operation, run)
        self._job.signals.done.connect(self._done)
        self._sync()
        QThreadPool.globalInstance().start(self._job)

    @Slot(str, object)
    def _done(self, operation, value):
        self._job = None
        if not self.isVisible():
            return
        if value is None:
            self.result.setPlainText(
                {
                    "invoke": "Could not confirm activation. Check the app before trying again.",
                    "guide": "Local guidance is unavailable. Check your verified-local model setup.",
                }.get(
                    operation, "Could not read this app. Try reopening it or refreshing the list."
                )
            )
        elif operation == "windows":
            self._windows = value
            self.windows.clear()
            for window in value:
                self.windows.addItem(f"{label(window['process'])} · {label(window['label'])}")
            self.windows.setCurrentIndex(-1)
            self.result.setPlainText("Select an app." if value else "No open apps found.")
        elif operation == "inspect":
            self._snapshot = value
            self._snapshot_at = time.monotonic()
            for i, control in enumerate(value["controls"], 1):
                self.controls.addItem(f"{i}. {label(control['label'])} ({control['kind']})")
            self.result.setPlainText(
                "Named controls read locally."
                if value["controls"]
                else "No supported controls found."
            )
        elif operation == "guide":
            self.result.setPlainText(value)
        elif operation == "invoke":
            self.result.setPlainText(
                "Windows accepted the button action. Check the app for the result."
            )
        self._sync()

    def _refresh(self):
        self._clear_controls()
        self._start("windows", lambda: query("windows"))

    def _inspect(self):
        index = self.windows.currentIndex()
        if index < 0:
            return
        window = self._windows[index]
        self._clear_controls()
        self._start("inspect", lambda: query("inspect", window=window))

    def _guide(self):
        if self._snapshot is None:
            return
        prompt = guidance_prompt(self.question.text(), self._snapshot["controls"])
        ask_local = self._ask_local

        def guide():
            reply = ask_local(prompt)
            return reply.text if not reply.error_code and not reply.proposed_tools else None

        self._start("guide", guide)

    def _invoke(self):
        index, row = self.windows.currentIndex(), self.controls.currentRow()
        snapshot = self._snapshot
        if snapshot is None or index < 0 or row < 0:
            return
        control = snapshot["controls"][row]
        if not control["invokable"]:
            return
        window = self._windows[index]
        box = QMessageBox(self)
        box.setWindowTitle("Confirm one Windows action")
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText(
            f'Activate "{label(control["label"])}" in {label(window["process"])}?\n'
            f"Window: {label(snapshot['root_label'])}\n"
            "Only continue if you recognize the app and understand what the button does."
        )
        box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(QMessageBox.StandardButton.Cancel)
        if box.exec() != QMessageBox.StandardButton.Yes:
            return
        if time.monotonic() - self._snapshot_at > 30:
            self._clear_controls()
            self.result.setPlainText("Selection expired. Read the app again before activating.")
            return
        self._clear_controls()
        self._start(
            "invoke",
            lambda: query(
                "invoke", window=window, control=control, root_label=snapshot["root_label"]
            ),
        )

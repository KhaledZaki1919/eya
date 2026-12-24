"""Requests that are not finished yet, in the project's own task store.

Kept in ~/.freefall/voice-tasks.sqlite so work can go on after a restart. A
finished request is deleted. Progress notes say which kind of step ran, never
the text that was typed or the keys that were pressed."""

from __future__ import annotations

from pathlib import Path

from ..commands import Command
from ..open_links import instant_link
from ..tasks import Task, TaskStore

KEEP = 30


def path() -> Path:
    return Path.home() / ".freefall" / "voice-tasks.sqlite"


def progress(cmd: Command) -> str:
    a = cmd.args
    if cmd.verb == "open":
        # Never which: the model may have copied the link off the screen, and
        # these notes go back to it as part of the user's own request.
        return "opened a link" if instant_link(str(a.get("text", ""))) else "opened an app or folder"
    if cmd.verb == "type":
        return f"typed {len(str(a.get('text', '')))} characters"
    return {"press": "pressed a key", "scroll": "scrolled", "drag": "dragged"}.get(cmd.verb, "clicked")


class Board:
    def __init__(self, file: str | Path = ":memory:"):
        self.store = TaskStore(file)
        self.store.db.execute("PRAGMA secure_delete=ON")
        self.current: int | None = None
        self.line: list[int] = []  # asked for with "after that", in order
        self.on_hold: list[int] = []  # that line after a stop: only resume() starts it again

    def begin(self, title: str, corrects: bool = False) -> None:
        """`corrects`: said while the current request was still running."""
        if corrects and self.current is not None and not self.store.notes(self.current, 1):
            self._drop(self.current)  # replaced before anything was done for it
        self.current = self.store.add(title, activate=True).id
        for old in self.open()[:-KEEP]:
            if old.id != self.current and old.id not in self.line + self.on_hold:
                self._drop(old.id)

    def queue(self, title: str) -> int:
        """Add to the line; how many are waiting now."""
        self.line.append(self.store.add(title).id)
        return len(self.line)

    def step(self, cmd: Command) -> None:
        if self.current is not None:
            self.store.note_for(self.current, progress(cmd))

    def finish(self) -> None:
        if self.current is not None:
            self._drop(self.current)
            self.current = None

    def hold(self) -> int:
        """The work was stopped: nothing in line starts by itself."""
        self.on_hold, self.line = self.line + self.on_hold, []
        return len(self.on_hold)

    def next(self) -> str | None:
        """Start the next request in line."""
        while self.line:
            task = self.store.get(self.line.pop(0))
            if task is not None:
                self.current = task.id
                self.store.activate(task.id)
                return task.title
        return None

    def resume(self) -> tuple[str, list[str]] | None:
        """The request that stopped last, and what was already done for it."""
        self.line, self.on_hold = self.on_hold + self.line, []
        waiting = [t for t in self.open() if t.id not in self.line]
        task = self.store.get(self.current) if self.current is not None else None
        task = task or (waiting[-1] if waiting else None)
        if task is None and self.line:
            task = self.store.get(self.line.pop(0))
        if task is None:
            return None
        self.current = task.id
        self.store.activate(task.id)
        return task.title, self.store.notes(task.id, 8)

    def open(self) -> list[Task]:
        return [t for t in self.store.list() if t.status != "done"]

    def clear(self) -> None:
        for task in self.store.list():
            self._drop(task.id)
        self.current, self.line, self.on_hold = None, [], []

    def _drop(self, key: int) -> None:
        with self.store.db:
            for table, column in (("tasks", "id"), ("notes", "task_id"), ("history", "task_id")):
                self.store.db.execute(f"DELETE FROM {table} WHERE {column}=?", (key,))

    def close(self) -> None:
        self.store.close()

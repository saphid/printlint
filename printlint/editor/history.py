"""A bounded edit history. Only text and the selected printer travel through it."""

from __future__ import annotations

from dataclasses import dataclass

MAX_EDITS = 50


@dataclass(frozen=True)
class Inputs:
    values: tuple[str, ...]
    printer: str


class History:
    def __init__(self, initial: Inputs) -> None:
        self.items = [initial]
        self.position = 0
        self._typing: int | None = None

    def finish_typing(self) -> None:
        self._typing = None

    @property
    def can_undo(self) -> bool:
        return self.position > 0

    @property
    def can_redo(self) -> bool:
        return self.position < len(self.items) - 1

    def record(self, inputs: Inputs) -> None:
        last = self.items[self.position]
        if inputs == last:
            return
        changed = [i for i, (a, b) in enumerate(zip(inputs.values, last.values, strict=True)) if a != b]
        field = changed[0] if len(changed) == 1 and inputs.printer == last.printer else None
        del self.items[self.position + 1:]
        if field is not None and field == self._typing:
            # Replacing a selection sends a deletion and one or more insertions.
            self.items[-1] = inputs
        else:
            self.items.append(inputs)
            if len(self.items) > MAX_EDITS + 1:
                self.items.pop(0)
        self._typing = field
        if self.items[-1] == self.items[-2]:
            self.items.pop()
            self.finish_typing()
        self.position = len(self.items) - 1

    def step(self, direction: int) -> Inputs | None:
        next_position = self.position + direction
        if not 0 <= next_position < len(self.items):
            return None
        self.finish_typing()
        self.position = next_position
        return self.items[self.position]

"""Feedback form choices shared by the CLI and MCP tool schema."""

from __future__ import annotations

from dataclasses import dataclass

FIELD_IDS = ("description", "command", "output", "environment")


@dataclass(frozen=True)
class Kind:
    key: str
    template: str
    label: str  # kind label, applied by the form together with "feedback"
    menu: str  # plain words for the prompt
    title: str  # default issue title
    fields: tuple[str, ...]


KINDS: dict[str, Kind] = {
    k.key: k
    for k in (
        Kind("confusing", "confusing-output.yml", "confusing-output", "The output was hard to understand", "Confusing output", FIELD_IDS),
        Kind(
            "wrong",
            "wrong-result.yml",
            "wrong-result",
            "A result looks wrong (a false alarm, or it missed a problem)",
            "Wrong result",
            FIELD_IDS,
        ),
        Kind("install", "install-problem.yml", "install-problem", "printlint will not install or run", "Install or run problem", FIELD_IDS),
        Kind("idea", "idea.yml", "idea", "An idea or a request", "Idea", ("description", "environment")),
    )
}

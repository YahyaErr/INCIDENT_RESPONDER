"""Prompts: one markdown file per stage with a `version:` front matter line.

The version is recorded in every llm_call event, so a change of behaviour can be traced to a
prompt change. Bump it whenever the text changes.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import cache
from importlib import resources

FRONT = re.compile(r"\A---\s*\nversion:\s*(\d+)\s*\n---\s*\n", re.M)


@dataclass(frozen=True)
class Prompt:
    name: str
    version: int
    text: str

    @property
    def ref(self) -> str:
        return f"{self.name}@v{self.version}"


@cache
def load(name: str) -> Prompt:
    raw = resources.files(__package__).joinpath(f"{name}.md").read_text()
    m = FRONT.match(raw)
    if not m:
        raise ValueError(f"prompt {name}.md has no 'version:' front matter")
    return Prompt(name, int(m[1]), raw[m.end() :].strip())


NAMES = ("system", "triage", "investigate", "root_cause", "confirm", "plan", "single", "postmortem")

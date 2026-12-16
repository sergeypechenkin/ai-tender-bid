"""Injectable structured-output model client for the commercial analysis (COM-01).

The analysis depends on the small ``StructuredModel`` interface only, so tests use fakes and
no live Azure is needed. ``FoundryStructuredModel`` is the managed-identity adapter over the
Foundry project client; it has not been run against a live deployment yet (see INF-06).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

PROMPT_DIR = Path(__file__).resolve().parent.parent / "prompts"


@dataclass(frozen=True)
class Prompt:
    name: str
    version: str
    text: str


@dataclass(frozen=True)
class ModelResponse:
    content: str  # JSON text that matches the requested schema
    input_tokens: int = 0
    output_tokens: int = 0


class StructuredModel(Protocol):
    async def generate(
        self, *, system: str, user: str, schema_name: str, schema: dict[str, Any]
    ) -> ModelResponse: ...


def load_prompt(name: str) -> Prompt:
    """Read ``src/prompts/<name>.md``: the first line is ``version: N``, the rest is the prompt."""
    first, _, body = (PROMPT_DIR / f"{name}.md").read_text(encoding="utf-8").partition("\n")
    key, _, version = first.partition(":")
    if key.strip() != "version" or not version.strip().isdigit():
        raise ValueError(f"Prompt {name} has no version header")
    return Prompt(name, version.strip(), body.strip())


class FoundryStructuredModel:
    """Chat completion with a strict JSON Schema through the Foundry project client."""

    def __init__(self, project_client: Any, deployment: str) -> None:
        self._project = project_client
        self.deployment = deployment

    async def generate(
        self, *, system: str, user: str, schema_name: str, schema: dict[str, Any]
    ) -> ModelResponse:
        async with self._project.get_openai_client() as openai:
            response = await openai.chat.completions.create(
                model=self.deployment,
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
                response_format={
                    "type": "json_schema",
                    "json_schema": {"name": schema_name, "schema": schema, "strict": True},
                },
            )
        usage = response.usage
        return ModelResponse(
            response.choices[0].message.content or "",
            int(getattr(usage, "prompt_tokens", 0) or 0),
            int(getattr(usage, "completion_tokens", 0) or 0),
        )

"""Processing step names, kept dependency-free so the deterministic orchestrator stays light."""

from typing import Final

# Execution order. ``template_parsing`` runs inside the start activity.
STEPS: Final = (
    "template_parsing",
    "indexing",
    "summary",
    "field_extraction",
    "catalog_suggestions",
    "form_answering",
    "writing",
)
# Steps whose results are model output or index writes: skipped on retry once recorded.
SKIPPABLE: Final = (
    "indexing",
    "summary",
    "field_extraction",
    "catalog_suggestions",
    "form_answering",
)

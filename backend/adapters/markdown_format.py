from __future__ import annotations

import re

_OUTER_MD_FENCE_RE = re.compile(
    r"^\s*```(?:markdown|md)\s*\n(?P<body>.*)\n```\s*$",
    re.DOTALL | re.IGNORECASE,
)

# Normalize ```uml, ```puml, or unlabeled ``` blocks that contain @startuml...@enduml
_UML_FENCE_RE = re.compile(
    r"```(?:uml|puml|plant-uml)?\s*\n(\s*@startuml[\s\S]*?@enduml\s*)\n```",
    re.IGNORECASE,
)


class MarkdownDiagramNormalizer:
    """Output adapter ensuring consistent Markdown, PlantUML, and ASCII blocks per page."""

    @classmethod
    def normalize(cls, raw_markdown: str) -> str:
        text = (raw_markdown or "").strip()
        if not text:
            return ""

        outer = _OUTER_MD_FENCE_RE.match(text)
        if outer:
            text = outer.group("body").strip()

        # Normalize any UML fence containing @startuml...@enduml to ```plantuml
        text = _UML_FENCE_RE.sub(
            lambda m: f"```plantuml\n{m.group(1).strip()}\n```",
            text,
        )
        return text

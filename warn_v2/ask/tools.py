"""What the model can look up: the public query tools, and the evidence search."""
from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable
from datetime import date
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.orm import Session

from warn_v2.api import mcp_server, query_tools
from warn_v2.evidence.vectors import Embedder

log = logging.getLogger(__name__)

MAX_CHARACTERS = 30_000  # of one result


class EvidenceArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: Annotated[str, Field(
        min_length=3, max_length=300, description="What to look for, as a short sentence.")]
    company_id: Annotated[int | None, Field(
        description="Only this company. Get its id from company_history.")] = None
    after: Annotated[date | None, Field(description="Published on or after this date.")] = None
    before: Annotated[date | None, Field(description="Published on or before this date.")] = None
    limit: Annotated[int, Field(ge=1, le=20)] = 8


EVIDENCE = (
    "Find why a layoff happened or what a company said: news headlines, passages of SEC reports "
    "and passages of the employers' own WARN letters, nearest in meaning first. It always returns "
    "something, so check that a result is about the right company and time before you use it. "
    "Give company_id when the question is about one company."
)
_EVIDENCE_LIMITS = [
    "For news there is only the headline, not the article.",
    "Letters are only the ones we hold, a small part of all notices.",
]

_embedder: Embedder | None = None
_embedder_lock = threading.Lock()


def _meaning(query: str) -> list[float]:
    """The model takes seconds and about 1 GB to load, so only once and when needed."""
    global _embedder
    with _embedder_lock:
        if _embedder is None:
            _embedder = Embedder()
        return _embedder.question(query)


def _evidence(db: Session, **args: Any) -> dict[str, Any]:
    # Not at the top: it imports the API package, which imports this module.
    from warn_v2.evidence.search import search_evidence

    meaning = _meaning(args["query"])
    found = search_evidence(db, meaning=meaning, **args)
    return {
        "caveats": _EVIDENCE_LIMITS,
        "results": [
            {
                "kind": {"sec": "SEC report", "letter": "WARN letter"}.get(e.kind, "headline"),
                "company": e.company,
                "company_id": e.company_id,
                "text": e.text,
                "url": e.url,
                "published_by": e.source_name,
                "published_on": e.published_on.isoformat() if e.published_on else None,
            }
            for e in found
        ],
    }


class Toolbox:
    def __init__(self) -> None:
        self._tools: dict[str, tuple[type[BaseModel], Callable[..., Any]]] = {}
        self.definitions: list[dict[str, Any]] = []
        # The MCP server has worked out the schemas already.
        server = mcp_server.build_server()
        for name, fn in query_tools.TOOLS.items():
            tool = server._tool_manager.get_tool(name)
            assert tool is not None
            self._add(name, mcp_server.DESCRIPTIONS[name], tool.parameters,
                      tool.fn_metadata.arg_model, fn)
        self._add("search_evidence", EVIDENCE, EvidenceArgs.model_json_schema(),
                  EvidenceArgs, _evidence)

    def _add(self, name: str, description: str, schema: dict[str, Any],
             args: type[BaseModel], fn: Callable[..., Any]) -> None:
        self._tools[name] = (args, fn)
        self.definitions.append(
            {"name": name, "description": description, "input_schema": schema})

    def run(self, db: Session, name: str, arguments: Any) -> tuple[str, bool]:
        """The result as JSON, or what went wrong in words, and whether it worked."""
        if name not in self._tools:
            return f"There is no tool {name!r}.", False
        args, fn = self._tools[name]
        try:
            if "\\u0000" in json.dumps(arguments):
                return "Text can't contain a NUL character.", False  # nor can Postgres
            given = args.model_validate(arguments)
            result = fn(db, **{field: getattr(given, field) for field in args.model_fields})
        except ValidationError as e:
            return "; ".join(
                f"{'.'.join(map(str, p['loc']))}: {p['msg']}" for p in e.errors()), False
        except query_tools.QueryError as e:
            return str(e), False
        except Exception:
            log.exception("ask: %s failed", name)
            return "This lookup failed on our side.", False
        text = result.model_dump_json() if isinstance(result, BaseModel) else json.dumps(result)
        if len(text) > MAX_CHARACTERS:
            return "The result is too long. Ask for less: a smaller limit, or more filters.", False
        return text, True

"""knowledge_search: hybrid retrieval over the project knowledge base.

Results are returned as ``search_result`` content blocks, so Claude cites them
natively (``search_result_location`` citations with source + title). A
tool_result that contains search results may contain *only* search results,
and citations must be enabled on all of them (they are, uniformly).
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from bosun.core.messages import Block
from bosun.tools.base import Tool, ToolContext, ToolResult, error


def _paragraph_blocks(text: str, max_blocks: int = 8) -> list[Block]:
    """Split a passage into text blocks: the block is the minimal citable unit."""
    paras = [p.strip() for p in text.split("\n\n") if p.strip()]
    if len(paras) > max_blocks:  # merge the tail so we stay within max_blocks
        paras = [*paras[: max_blocks - 1], "\n\n".join(paras[max_blocks - 1 :])]
    return [{"type": "text", "text": p} for p in paras] or [
        {"type": "text", "text": text.strip() or "(empty)"}
    ]


class KnowledgeSearchInput(BaseModel):
    query: str = Field(description="What to look for, phrased as a question or key terms.")
    top_k: int | None = Field(None, description="Number of passages to return (default 6, max 12).")
    path_glob: str | None = Field(
        None, description='Restrict to files matching a glob, e.g. "docs/**" or "*.md".'
    )


class KnowledgeSearch(Tool):
    name = "knowledge_search"
    description = (
        "Search the project's indexed knowledge base (documentation, notes, specs and code listed under "
        "resources) with hybrid keyword + semantic retrieval. Call it before answering questions about the "
        "material it covers, and cite the passages you use. Search again with different terms if the first "
        "results don't answer the question."
    )
    Input = KnowledgeSearchInput
    read_only = True

    def label(self, args: KnowledgeSearchInput) -> str:
        return f"knowledge_search({args.query[:80]})"

    async def run(self, args: KnowledgeSearchInput, ctx: ToolContext) -> ToolResult:
        kb = ctx.services.knowledge
        if kb is None:
            return error("No knowledge base is configured for this project (set rag.paths and run /index).")
        hits = await kb.search(args.query, min(args.top_k or ctx.settings.rag.top_k, 12), args.path_glob)
        if not hits:
            return ToolResult(
                "No relevant passages found in the knowledge base. Try different search terms.",
                summary="No matches",
            )
        blocks: list[Block] = []
        for h in hits:
            title = f"{h.path} › {h.heading}" if h.heading else h.path
            blocks.append(
                {
                    "type": "search_result",
                    "source": h.source,
                    "title": title[:200],
                    "content": _paragraph_blocks(h.text),
                    "citations": {"enabled": True},
                }
            )
        preview = "\n".join(h.source for h in hits[:6])
        return ToolResult(
            blocks, summary=f"Found {len(hits)} passage{'s' if len(hits) != 1 else ''}", preview=preview
        )

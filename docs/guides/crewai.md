# CrewAI Integration

> **Canonical guide:** See [docs/integrations/crewai.md](../integrations/crewai.md) for full setup, compatibility notes, and end-to-end examples.

Agentic Memory provides CrewAI integration adapters backed by `MemoryClient`:

- `AgenticMemoryMemory` (`agentic_memory.integrations.crewai.memory`) — crew memory slot supporting both CrewAI 0.x (`save`/`search`) and 1.x (`remember`/`recall`).
- `AgenticMemorySearchTool` and `AgenticMemorySaveTool` (`agentic_memory.integrations.crewai.tool`) — per-agent tools for searching and saving memories.

## Quick install

```bash
pip install "agentic-memory[crewai]"
```

Requires Python 3.11–3.13 (`tiktoken` wheel constraint) and `crewai>=1.0`. Set `AGENTIC_MEMORY_DB_PATH` (or pass `db_path`) to choose your SQLite database; see the [canonical CrewAI integration doc](../integrations/crewai.md) for full details.

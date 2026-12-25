# LangChain Integration

> **Canonical guide:** See [docs/integrations/langchain.md](../integrations/langchain.md) for full setup, schemas, and troubleshooting.

Agentic Memory provides LangChain integration adapters backed by `MemoryClient`:

- `AgenticMemoryRetriever` (`agentic_memory.integrations.langchain.retriever`) — `BaseRetriever` / `Runnable` wrapper over `MemoryClient.search()`.
- `AgenticMemoryChatHistory` (`agentic_memory.integrations.langchain.history`) — `BaseChatMessageHistory` storing tagged session memories.
- `search_tool` and `save_tool` (`agentic_memory.integrations.langchain.tool`) — `StructuredTool` wrappers for agent tool calls.
- `AgenticMemoryCallbackHandler` (`agentic_memory.integrations.langchain.callback`) — `BaseCallbackHandler` for auto-persisting LLM prompts and responses.

## Quick install

```bash
pip install "agentic-memory[langchain]"
```

Requires Python ≥3.11, `langchain-core>=0.2.0`, and `langchain-community>=0.2.0`. Set `AGENTIC_MEMORY_DB_PATH` (or pass `db_path`) to choose your SQLite database; see the [canonical LangChain integration doc](../integrations/langchain.md) for full details.

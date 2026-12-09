"""Background index building for uploaded tenant databases.

Runs in the API process (single worker thread, see ``worker.py``) and uses ONLY the
local embedding model configured through ``agent.yml`` (default: fastembed, offline
files under ``HF_HOME``). It never calls an LLM: the two steps below are the same ones
the CLI performs on first connecting to a database, verified in M0 with the LLM factories
replaced by "raise on call".
"""

import gc
from typing import Any, Dict, Optional

from dataengineer.configuration.agent_config import AgentConfig
from dataengineer.storage.schema_metadata.local_init import init_local_schema
from dataengineer.storage.schema_metadata.store import SchemaWithValueRAG
from dataengineer.tools.db_tools.db_manager import DBManager
from dataengineer.utils.loggings import get_logger

logger = get_logger(__name__)


class Indexer:
    """Interface used by the upload worker (tests substitute a fast fake)."""

    def build(self, config: AgentConfig) -> Dict[str, Any]:
        raise NotImplementedError


class LocalIndexer(Indexer):
    """Schema + value index with the local embedding model (``init_local_schema``)."""

    def build(self, config: AgentConfig) -> Dict[str, Any]:
        store = SchemaWithValueRAG(config)
        try:
            init_local_schema(
                store,
                config,
                DBManager(config.datasource_configs),
                "overwrite",
                table_type="full",
                pool_size=1,
            )
            store.after_init()
            result = {"schema": int(store.get_schema_size()), "value": int(store.get_value_size())}
        finally:
            # Release the ONNX embedding session: the API process must not keep
            # ~100 MB of model memory around between uploads.
            del store
            gc.collect()
        logger.info(f"Tenant index built for {config.project_name}: {result}")
        return result


_indexer: Optional[Indexer] = None


def get_indexer() -> Indexer:
    global _indexer
    if _indexer is None:
        _indexer = LocalIndexer()
    return _indexer


def set_indexer(indexer: Indexer) -> None:
    """Replace the process-wide indexer (tests)."""
    global _indexer
    _indexer = indexer

"""历史导入入口，沿用同一组类型和实现。"""

from autocoding_agent.services.investigation.page_catalog import (
    MAX_CATALOG_CHARACTERS,
    CatalogSnapshot,
    MenuCatalogConfig,
    MenuCatalogService,
)

__all__ = [
    "CatalogSnapshot",
    "MAX_CATALOG_CHARACTERS",
    "MenuCatalogConfig",
    "MenuCatalogService",
]

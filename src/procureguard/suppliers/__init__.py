"""Mock supplier storefronts and catalogs for ProcureGuard."""

from .app import app
from .catalog import get_default_catalogs

__all__ = ["app", "get_default_catalogs"]

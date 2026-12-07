"""Stable access to the pinned, unchanged NavArena v2.1 export definitions."""
from functools import lru_cache


@lru_cache(maxsize=1)
def upstream():
    from vendor import navarena_export_contract
    return navarena_export_contract

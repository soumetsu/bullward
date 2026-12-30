"""Multi-Asset PAPER trading & automation package (Prompt 100).

Covers Crypto (Spot), Events (Prediction Markets), Futures (CME Micro & E-Mini),
Forex (Spot FX), and Fixed Income & Macro / Spot Commodities in strictly isolated
``ma_*`` tables (Schema v22), PAPER mode only.
"""

from .types import ASSET_CLASSES, ASSET_CLASS_META, AssetClass

__all__ = ["ASSET_CLASSES", "ASSET_CLASS_META", "AssetClass"]

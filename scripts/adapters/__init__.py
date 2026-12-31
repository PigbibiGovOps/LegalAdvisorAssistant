"""Modular channel adapter package for LegalAdvisorAssistant."""
from __future__ import annotations

from .base import (
    CHANNELS_CONFIG_PATH,
    DEFAULT_UA,
    AdapterError,
    BaseChannelAdapter,
    append_receipt_to_ledger,
    collect_portal_sms_otp,
    load_channels_config,
    resolve_captcha_code,
    resolve_petition_portal,
)
from .consumer12315 import Consumer12315Adapter, resolve_12315_credentials
from .court_online import COURT_FILING_STATUS_MAP, CourtOnlineAdapter
from .gd_ysqgk import GdYsqgkAdapter, resolve_gd_ysqgk_phone
from .gdla_bar import GuangdongBarAdapter
from .hotline12345 import HOTLINE_PORTALS, Hotline12345Adapter
from .petition import PetitionAdapter
from .registry import ADAPTER_REGISTRY, get_adapter, list_channels
from .web_portal import WebPortalAdapter
from .womail import WoMailAdapter, _decode_mime_header

__all__ = [
    "ADAPTER_REGISTRY",
    "CHANNELS_CONFIG_PATH",
    "COURT_FILING_STATUS_MAP",
    "DEFAULT_UA",
    "HOTLINE_PORTALS",
    "AdapterError",
    "BaseChannelAdapter",
    "Consumer12315Adapter",
    "CourtOnlineAdapter",
    "GdYsqgkAdapter",
    "GuangdongBarAdapter",
    "Hotline12345Adapter",
    "PetitionAdapter",
    "WebPortalAdapter",
    "WoMailAdapter",
    "_decode_mime_header",
    "append_receipt_to_ledger",
    "collect_portal_sms_otp",
    "get_adapter",
    "list_channels",
    "load_channels_config",
    "resolve_12315_credentials",
    "resolve_captcha_code",
    "resolve_gd_ysqgk_phone",
    "resolve_petition_portal",
]

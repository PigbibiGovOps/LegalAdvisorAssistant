#!/usr/bin/env python3
"""Declarative adapter registry and factory for LegalAdvisorAssistant."""
from __future__ import annotations

import re

import approval_store as aps
import session_manager as sm

from .base import AdapterError, BaseChannelAdapter
from .consumer12315 import Consumer12315Adapter
from .court_online import CourtOnlineAdapter
from .gd_ysqgk import GdYsqgkAdapter
from .gdla_bar import GuangdongBarAdapter
from .hotline12345 import Hotline12345Adapter
from .petition import PetitionAdapter
from .web_portal import WebPortalAdapter
from .womail import WoMailAdapter

ADAPTER_REGISTRY: dict[str, type[BaseChannelAdapter]] = {
    "12315": Consumer12315Adapter,
    "womail": WoMailAdapter,
    "email": WoMailAdapter,
    "court_online": CourtOnlineAdapter,
    "petition": PetitionAdapter,
    "hotline12345": Hotline12345Adapter,
    "gdla_bar": GuangdongBarAdapter,
    "gd_ysqgk": GdYsqgkAdapter,
    "web_portal": WebPortalAdapter,
    "12309": WebPortalAdapter,
    "12388": WebPortalAdapter,
    "12389": WebPortalAdapter,
    "judicial": WebPortalAdapter,
    "regulatory": WebPortalAdapter,
}


def list_channels() -> list[str]:
    return sorted(ADAPTER_REGISTRY.keys())


_SAFE_CHANNEL_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


def get_adapter(
    channel: str,
    *,
    approval_store: aps.ApprovalStore | None = None,
    session_mgr: sm.SessionManager | None = None,
    region: str = "",
    level: str = "",
) -> BaseChannelAdapter:
    norm_ch = str(channel or "").strip()
    cls = ADAPTER_REGISTRY.get(norm_ch)
    if cls is None:
        if norm_ch == "print":
            raise AdapterError("渠道 print 仅用于线下打印，不执行线上提交")
        if _SAFE_CHANNEL_RE.fullmatch(norm_ch):
            # Muse-style universal fallback: any unseen online portal routes cleanly to WebPortalAdapter
            return WebPortalAdapter(
                channel_id=norm_ch,
                approval_store=approval_store,
                session_mgr=session_mgr,
            )
        raise AdapterError(f"非法渠道标识：{channel}")
    if cls is PetitionAdapter:
        return PetitionAdapter(
            approval_store=approval_store,
            session_mgr=session_mgr,
            region=region,
            level=level,
        )
    if cls is Hotline12345Adapter:
        return Hotline12345Adapter(
            approval_store=approval_store,
            session_mgr=session_mgr,
            region=region or "guangzhou",
        )
    if cls is WebPortalAdapter:
        return WebPortalAdapter(
            channel_id=channel,
            approval_store=approval_store,
            session_mgr=session_mgr,
        )
    return cls(approval_store=approval_store, session_mgr=session_mgr)

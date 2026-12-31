#!/usr/bin/env python3
"""Backward-compatible facade re-exporting modular channel adapters from `scripts/adapters/`.

Hard architectural invariants enforced across every adapter:
  - `prepare()` ALWAYS runs deterministic `gate_check` and NEVER clicks Submit / Send.
  - `commit(approval_id)` ALWAYS calls `ApprovalStore.verify_ready_for_commit()` first.
  - Any ambiguous/timeout submission outcome records `SUBMISSION_UNKNOWN` and NEVER auto-retries.
"""
from __future__ import annotations

from adapters import (  # noqa: F401
    ADAPTER_REGISTRY,
    CHANNELS_CONFIG_PATH,
    COURT_FILING_STATUS_MAP,
    DEFAULT_UA,
    HOTLINE_PORTALS,
    AdapterError,
    BaseChannelAdapter,
    Consumer12315Adapter,
    CourtOnlineAdapter,
    GdYsqgkAdapter,
    GuangdongBarAdapter,
    Hotline12345Adapter,
    PetitionAdapter,
    WebPortalAdapter,
    WoMailAdapter,
    _decode_mime_header,
    append_receipt_to_ledger,
    collect_portal_sms_otp,
    get_adapter,
    list_channels,
    load_channels_config,
    resolve_12315_credentials,
    resolve_captcha_code,
    resolve_gd_ysqgk_phone,
    resolve_petition_portal,
)

"""Identity from Authelia forward-auth headers, trusted only from the reverse proxy."""
from __future__ import annotations

import ipaddress
from dataclasses import dataclass
from typing import Mapping

from .config import Config


@dataclass(frozen=True)
class Identity:
    user: str
    is_admin: bool
    can_zip: bool = False


def _trusted(cfg: Config, remote_addr: str | None) -> bool:
    try:
        address = ipaddress.ip_address(remote_addr or "")
    except ValueError:
        return False
    for cidr in cfg.trusted_proxies:
        try:
            if address in ipaddress.ip_network(cidr, strict=False):
                return True
        except ValueError:
            continue
    return False


def identify(cfg: Config, remote_addr: str | None, headers: Mapping[str, str]) -> Identity | None:
    """The caller's identity, or None when there is no valid one."""
    if cfg.auth_disabled:
        return Identity(cfg.dev_user, True, True)
    if not _trusted(cfg, remote_addr):
        return None
    user = (headers.get("Remote-User") or "").strip()
    groups = {g.strip() for g in (headers.get("Remote-Groups") or "").split(",") if g.strip()}
    if not user:
        return None
    if cfg.admin_group in groups:
        return Identity(user, True, True)
    if cfg.user_group in groups:
        return Identity(user, False, cfg.trusted_group in groups)
    return None

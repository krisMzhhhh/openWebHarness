"""Synthetic credentials for tests that use readable workspace names."""

import hashlib

from app.auth.base import id_number_check_digit_ok


aliases: dict[str, str] = {}


def id_number_for(alias: str) -> str:
    # The all-zero area code keeps fixtures distinct from assigned ID numbers.
    digest = int.from_bytes(hashlib.sha256(alias.encode()).digest()[:8], "big")
    prefix = f"000000{digest % (10**11):011d}"
    number = next(prefix + digit for digit in "0123456789X" if id_number_check_digit_ok(prefix + digit))
    aliases[number] = alias
    return number


def account_fields(alias: str) -> dict[str, str]:
    return {"id_number": id_number_for(alias), "full_name": alias, "department": "Test", "phone": "13800138000"}

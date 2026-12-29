"""Typed errors for SpaceTraders API responses.

Error codes come from https://docs.spacetraders.io/api-guide/response-errors
(the list there is not exhaustive; unknown codes become a plain ApiError).
"""

from __future__ import annotations

from enum import IntEnum
from typing import Any


class ErrorCode(IntEnum):
    COOLDOWN_CONFLICT = 4000
    WAYPOINT_NO_ACCESS = 4001
    RESOURCE_LOCKED = 4002  # another request on the same ship or credits is still running
    NAVIGATE_IN_TRANSIT = 4200
    NAVIGATE_INVALID_DESTINATION = 4201
    NAVIGATE_INSUFFICIENT_FUEL = 4203
    NAVIGATE_SAME_DESTINATION = 4204
    EXTRACT_INVALID_WAYPOINT = 4205
    JUMP_MISSING_ANTIMATTER = 4212
    SHIP_IN_TRANSIT = 4214
    CARGO_EXCEEDS_LIMIT = 4217
    CARGO_MISSING = 4218
    CARGO_UNIT_COUNT = 4219
    SURVEY_VERIFICATION = 4220
    SURVEY_EXPIRED = 4221
    SURVEY_WAYPOINT_TYPE = 4222
    SURVEY_ORBIT = 4223
    SURVEY_EXHAUSTED = 4224
    REFUEL_DOCKED = 4225
    REFUEL_INVALID_WAYPOINT = 4226
    CARGO_FULL = 4228
    WAYPOINT_CHARTED = 4230
    TRANSFER_SHIP_NOT_FOUND = 4231
    TRANSFER_NOT_OURS = 4232
    TRANSFER_SAME_SHIP = 4233
    TRANSFER_LOCATION = 4234  # the two ships are not in the same place
    NOT_IN_ORBIT = 4236
    MISSING_SURVEYOR = 4240
    MISSING_MINING_LASERS = 4243
    NOT_DOCKED = 4244
    EXTRACT_DESTABILIZED = 4253
    JUMP_ORIGIN_UNDER_CONSTRUCTION = 4256
    MISSING_GAS_PROCESSOR = 4257
    MISSING_GAS_SIPHONS = 4258
    SIPHON_INVALID_WAYPOINT = 4259
    SIPHON_PERMISSION = 4260
    WAYPOINT_NO_YIELD = 4261
    JUMP_DESTINATION_UNDER_CONSTRUCTION = 4262
    CONTRACT_NOT_AUTHORIZED = 4500
    FULFILL_CONTRACT_DELIVERY = 4502
    CONTRACT_DEADLINE = 4503
    CONTRACT_FULFILLED = 4504
    CONTRACT_NOT_ACCEPTED = 4505
    CONTRACT_NOT_OURS = 4506
    DELIVER_TERMS = 4508
    DELIVER_FULFILLED = 4509
    DELIVER_INVALID_LOCATION = 4510
    MARKET_INSUFFICIENT_CREDITS = 4600
    MARKET_NO_PURCHASE = 4601
    MARKET_NOT_SOLD = 4602
    MARKET_NOT_FOUND = 4603
    MARKET_UNIT_LIMIT = 4604


SURVEY_CODES = frozenset(
    {
        ErrorCode.SURVEY_VERIFICATION,
        ErrorCode.SURVEY_EXPIRED,
        ErrorCode.SURVEY_EXHAUSTED,
    }
)

# Errors that mean our picture of the ship is wrong: refetch it.
RESYNC_CODES = frozenset(
    {
        ErrorCode.NAVIGATE_IN_TRANSIT,
        ErrorCode.NAVIGATE_SAME_DESTINATION,
        ErrorCode.SHIP_IN_TRANSIT,
        ErrorCode.CARGO_EXCEEDS_LIMIT,
        ErrorCode.CARGO_MISSING,
        ErrorCode.CARGO_UNIT_COUNT,
        ErrorCode.CARGO_FULL,
        ErrorCode.NOT_IN_ORBIT,
        ErrorCode.NOT_DOCKED,
        ErrorCode.REFUEL_DOCKED,
        ErrorCode.SURVEY_ORBIT,
    }
)


class TransportError(Exception):
    """The request may or may not have reached the server (timeout, connection error)."""


class TaskExpired(Exception):
    """The task could not run before its ``expires`` time."""


class ApiError(Exception):
    def __init__(self, status: int, code: int | None, message: str, data: dict[str, Any] | None = None):
        super().__init__(f"{status} {code}: {message}")
        self.status = status
        self.code = code
        self.message = message
        self.data = data or {}


class AuthError(ApiError):
    """Token missing, invalid, or the player no longer exists (often after a server reset)."""


class CooldownError(ApiError):
    @property
    def remaining_seconds(self) -> float | None:
        cooldown = self.data.get("cooldown")
        if isinstance(cooldown, dict) and cooldown.get("remainingSeconds") is not None:
            return float(cooldown["remainingSeconds"])
        return None


class SurveyError(ApiError):
    """The survey expired, was exhausted, or failed verification: drop it."""


def error_from_response(status: int, body: Any) -> ApiError:
    err = body.get("error", {}) if isinstance(body, dict) else {}
    if not isinstance(err, dict):
        err = {}
    code = err.get("code")
    message = err.get("message") or f"HTTP {status}"
    data = err.get("data") if isinstance(err.get("data"), dict) else {}
    cls: type[ApiError] = ApiError
    if status == 401 or (isinstance(code, int) and 4100 <= code < 4200):
        cls = AuthError
    elif code == ErrorCode.COOLDOWN_CONFLICT:
        cls = CooldownError
    elif code in SURVEY_CODES:
        cls = SurveyError
    return cls(status, code, message, data)

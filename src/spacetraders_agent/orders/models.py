"""ShipOrders: one object per ship, shaped like a future Kubernetes custom resource.

These pydantic models are the single source of truth for the schema; the
CRD's openAPIV3Schema will be generated from them later.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic.alias_generators import to_camel

# Placeholder group: rename before creating the CRD (hard to change afterwards).
API_GROUP = "fleet.spacetraders-agent.local"
API_VERSION = f"{API_GROUP}/v1alpha1"
KIND = "ShipOrders"

_DNS_LABEL = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$")


class Strict(BaseModel):
    """Rejects unknown fields, like a CRD structural schema would."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="forbid")


class SurveySpec(Strict):
    mode: Literal["auto", "off"] = "auto"
    min_wanted_fraction: float = Field(0.5, ge=0.0, le=1.0)


class ContractSpec(Strict):
    """Deliver mined goods for an accepted contract before selling the rest."""

    contract_id: str = Field(min_length=1)
    fulfill_when_complete: bool = True


class MinerSpec(Strict):
    extract_waypoint: str = Field(min_length=1)
    sell_market: str = Field(min_length=1)
    keep: list[str] = []  # empty = keep everything
    jettison_others: bool = True
    unload_at_cargo_fraction: float = Field(0.9, gt=0.0, le=1.0)
    flight_mode: Literal["CRUISE", "BURN", "DRIFT", "STEALTH"] = "CRUISE"
    refuel_below_fraction: float = Field(0.5, ge=0.0, le=1.0)
    survey: SurveySpec = SurveySpec()
    contract: ContractSpec | None = None


class ShipOrdersSpec(Strict):
    ship_symbol: str = Field(min_length=1)
    paused: bool = False
    priority_class: Literal["contracts", "revenue", "scouting"] = "revenue"
    behavior: Literal["miner"] = "miner"
    miner: MinerSpec | None = None

    @model_validator(mode="after")
    def _behavior_has_config(self) -> ShipOrdersSpec:
        if self.behavior == "miner" and self.miner is None:
            raise ValueError("spec.miner is required when spec.behavior is 'miner'")
        return self


class Metadata(BaseModel):
    # Kubernetes adds uid, resourceVersion and more; accept and ignore them.
    model_config = ConfigDict(extra="ignore")

    name: str
    labels: dict[str, str] = {}
    annotations: dict[str, str] = {}

    @field_validator("name")
    @classmethod
    def _dns_label(cls, value: str) -> str:
        if not _DNS_LABEL.match(value) or len(value) > 63:
            raise ValueError("metadata.name must be a lowercase DNS label, e.g. the ship symbol lowercased")
        return value


class ShipOrders(Strict):
    api_version: str
    kind: Literal["ShipOrders"]
    metadata: Metadata
    spec: ShipOrdersSpec
    status: dict[str, Any] | None = None  # written by the controller only; ignored on input

    @field_validator("api_version")
    @classmethod
    def _known_version(cls, value: str) -> str:
        if value != API_VERSION:
            raise ValueError(f"apiVersion must be {API_VERSION!r}")
        return value

    def spec_hash(self) -> str:
        """Stands in for metadata.generation until orders live in Kubernetes."""
        payload = json.dumps(self.spec.model_dump(mode="json", by_alias=True), sort_keys=True)
        return hashlib.sha256(payload.encode()).hexdigest()[:12]

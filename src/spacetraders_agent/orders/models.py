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
    """Survey an asteroid and add the results to the shared survey store.

    Any ship whose ``mine`` orders name the same waypoint can mine with them.
    """

    waypoint: str | None = None  # defaults to mine.waypoint when both are set
    # Stop surveying while this many unexpired surveys exist for the waypoint,
    # so a survey-only ship does not spend requests on surveys nobody uses.
    max_active_surveys: int = Field(10, ge=1)


class ContractSpec(Strict):
    """Deliver mined goods for an accepted contract before selling the rest."""

    contract_id: str = Field(min_length=1)
    fulfill_when_complete: bool = True


class MineSpec(Strict):
    waypoint: str = Field(min_length=1)
    sell_market: str = Field(min_length=1)
    keep: list[str] = []  # empty = keep everything
    jettison_others: bool = True
    unload_at_cargo_fraction: float = Field(0.9, gt=0.0, le=1.0)
    refuel_below_fraction: float = Field(0.5, ge=0.0, le=1.0)
    # Mine with the best stored survey for the waypoint, whichever ship made it.
    use_surveys: bool = True
    # Only use a survey when at least this share of its deposits are wanted goods.
    min_survey_match: float = Field(0.5, ge=0.0, le=1.0)
    contract: ContractSpec | None = None


class ShipOrdersSpec(Strict):
    """``survey`` and ``mine`` are independent: set either one, or both."""

    ship_symbol: str = Field(min_length=1)
    paused: bool = False
    priority_class: Literal["contracts", "revenue", "scouting"] = "revenue"
    flight_mode: Literal["CRUISE", "BURN", "DRIFT", "STEALTH"] = "CRUISE"
    survey: SurveySpec | None = None
    mine: MineSpec | None = None

    @model_validator(mode="after")
    def _check_work(self) -> ShipOrdersSpec:
        if self.survey is None and self.mine is None:
            raise ValueError("set spec.survey, spec.mine or both")
        if self.survey is not None:
            if self.mine is None:
                if not self.survey.waypoint:
                    raise ValueError("spec.survey.waypoint is required when spec.mine is not set")
            elif self.survey.waypoint is None:
                self.survey.waypoint = self.mine.waypoint
            elif self.survey.waypoint != self.mine.waypoint:
                raise ValueError("spec.survey.waypoint must match spec.mine.waypoint when both are set")
        return self

    @property
    def roles(self) -> str:
        """``survey``, ``mine`` or ``survey+mine``, for logs and status."""
        return "+".join(name for name, part in (("survey", self.survey), ("mine", self.mine)) if part is not None)

    @property
    def work_waypoint(self) -> str:
        if self.mine is not None:
            return self.mine.waypoint
        assert self.survey is not None and self.survey.waypoint
        return self.survey.waypoint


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

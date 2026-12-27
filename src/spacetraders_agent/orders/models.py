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
    """Deliver gathered goods for an accepted contract before selling the rest."""

    contract_id: str = Field(min_length=1)
    fulfill_when_complete: bool = True


class GatherSpec(Strict):
    """What ``mine`` and ``siphon`` share: fill the hold at ``waypoint``, sell at ``sell_market``."""

    waypoint: str = Field(min_length=1)
    sell_market: str = Field(min_length=1)
    keep: list[str] = []  # empty = keep everything
    jettison_others: bool = True
    unload_at_cargo_fraction: float = Field(0.9, gt=0.0, le=1.0)
    refuel_below_fraction: float = Field(0.5, ge=0.0, le=1.0)
    contract: ContractSpec | None = None


class MineSpec(GatherSpec):
    """Mine an asteroid. Needs a mining laser mount."""

    # Mine with the best stored survey for the waypoint, whichever ship made it.
    use_surveys: bool = True
    # Only use a survey when at least this share of its deposits are wanted goods.
    min_survey_match: float = Field(0.5, ge=0.0, le=1.0)


class SiphonSpec(GatherSpec):
    """Siphon a gas giant. Needs a gas siphon mount and a gas processor module.

    ``sell_market`` is the refinery: any market that buys the gas. The game has
    no refinery waypoint type.
    """


class ShipOrdersSpec(Strict):
    """What one ship does: ``survey``, ``mine``, both of those, or ``siphon``."""

    ship_symbol: str = Field(min_length=1)
    paused: bool = False
    priority_class: Literal["contracts", "revenue", "scouting"] = "revenue"
    flight_mode: Literal["CRUISE", "BURN", "DRIFT", "STEALTH"] = "CRUISE"
    survey: SurveySpec | None = None
    mine: MineSpec | None = None
    siphon: SiphonSpec | None = None

    @model_validator(mode="after")
    def _check_work(self) -> ShipOrdersSpec:
        if self.siphon is not None:
            # Asteroids and gas giants are different places, and surveys only
            # apply to mining, so one ship does one or the other.
            if self.survey is not None or self.mine is not None:
                raise ValueError("spec.siphon cannot be combined with spec.survey or spec.mine; use a separate ship")
            return self
        if self.survey is None and self.mine is None:
            raise ValueError("set spec.survey, spec.mine or both, or spec.siphon")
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
        """``survey``, ``mine``, ``survey+mine`` or ``siphon``, for logs and status."""
        parts = (("survey", self.survey), ("mine", self.mine), ("siphon", self.siphon))
        return "+".join(name for name, part in parts if part is not None)

    @property
    def gather(self) -> MineSpec | SiphonSpec | None:
        """The part that fills the hold and sells it, or None for a survey-only ship."""
        return self.mine or self.siphon

    @property
    def work_waypoint(self) -> str:
        if self.gather is not None:
            return self.gather.waypoint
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

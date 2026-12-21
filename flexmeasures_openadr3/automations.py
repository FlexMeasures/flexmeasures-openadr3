"""
The OpenADR 3 fetch-events automation type.

A polling schedule is a FlexMeasures automation of this type on a VEN client's asset:
FlexMeasures decides when it is due, queues its job on the ingestion queue and saves the beliefs it returns.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

import timely_beliefs as tb
from flexmeasures.data import db
from flexmeasures.data.automations import AutomationHandler
from flexmeasures.data.models.data_sources import DataGenerator
from flexmeasures.data.models.time_series import Sensor
from flexmeasures.data.schemas.sensors import SensorIdField
from marshmallow import Schema, ValidationError, fields, pre_dump, validates_schema

from flexmeasures_openadr3.utils.vtn_events import (
    PayloadTypeSensorMapping,
    event_payloads_to_beliefs,
    fetch_events,
    validate_no_overlapping_events,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from rq.job import Job

FETCH_EVENTS_AUTOMATION_TYPE = "openadr3-fetch-events"
OPENADR_EVENT_SOURCE_NAME = "OpenADR 3 VTN"
# Keys of a polling schedule's fetch configuration, as stored on its automation.
TARGETS_KEY = "targets"
IMPORT_SENSOR_KEY = "import-sensor"
EXPORT_SENSOR_KEY = "export-sensor"


class FetchEventsConfigSchema(Schema):
    """What a polling schedule fetches: the targets to filter events on, and the sensors to record each limit type on."""

    targets = fields.List(fields.Str(), data_key=TARGETS_KEY, load_default=list)
    import_sensor = SensorIdField(data_key=IMPORT_SENSOR_KEY, load_default=None, allow_none=True)
    export_sensor = SensorIdField(data_key=EXPORT_SENSOR_KEY, load_default=None, allow_none=True)

    @pre_dump
    def _leave_out_unset_sensors(self, data: dict[str, Any], **_kwargs: object) -> dict[str, Any]:
        """Leave out a limit type that is not fetched, as a sensor field cannot dump None."""
        return {key: value for key, value in data.items() if value is not None}

    @validates_schema
    def _require_a_sensor(self, data: dict[str, Any], **_kwargs: object) -> None:
        if data.get("import_sensor") is None and data.get("export_sensor") is None:
            msg = "Set an import-sensor and/or an export-sensor."
            raise ValidationError(msg)
        sensors = [sensor for sensor in (data.get("import_sensor"), data.get("export_sensor")) if sensor is not None]
        if len({sensor.generic_asset_id for sensor in sensors}) > 1:
            msg = "The import-sensor and export-sensor must belong to the same VEN client."
            raise ValidationError(msg)


@dataclass(frozen=True, slots=True)
class FetchEventsConfig:
    """What a polling schedule fetches, as a typed view on its automation's configuration."""

    targets: list[str]
    import_sensor: Sensor | None = None
    export_sensor: Sensor | None = None

    @classmethod
    def from_loaded(cls, data: Mapping[str, Any]) -> FetchEventsConfig:
        """Read a configuration as FetchEventsConfigSchema loads it."""
        return cls(
            targets=list(data["targets"]),
            import_sensor=data.get("import_sensor"),
            export_sensor=data.get("export_sensor"),
        )

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> FetchEventsConfig:
        """
        Read a configuration as stored on an automation.

        Unlike loading it through FetchEventsConfigSchema, this leaves out a sensor that no longer exists
        instead of failing, so a polling schedule whose sensor was deleted can still be shown and edited.
        """
        import_sensor_id = data.get(IMPORT_SENSOR_KEY)
        export_sensor_id = data.get(EXPORT_SENSOR_KEY)
        return cls(
            targets=[str(target) for target in data.get(TARGETS_KEY, [])],
            import_sensor=db.session.get(Sensor, import_sensor_id) if import_sensor_id is not None else None,
            export_sensor=db.session.get(Sensor, export_sensor_id) if export_sensor_id is not None else None,
        )

    def to_json(self) -> dict[str, Any]:
        """Serialize as stored on an automation, referring to sensors by id and leaving out a limit type that is not fetched."""
        return cast(
            "dict[str, Any]",
            FetchEventsConfigSchema().dump({"targets": list(self.targets), "import_sensor": self.import_sensor, "export_sensor": self.export_sensor}),
        )


class FetchEventsParametersSchema(Schema):
    """A fetch takes no parameters per run: it always fetches the events the VTN currently holds."""


class OpenADREventFetcher(DataGenerator):
    """Fetches capacity-limit events from the VTN of the VEN client whose sensors it records on."""

    __data_generator_base__ = "ingestor"
    __version__ = "1"
    _config_schema = FetchEventsConfigSchema()
    _parameters_schema = FetchEventsParametersSchema()

    @classmethod
    def get_data_source_info(cls) -> dict:
        """Record the fetched events under a source named after where they come from."""
        source_info = cast("dict", super().get_data_source_info())
        source_info["source"] = OPENADR_EVENT_SOURCE_NAME
        return source_info

    @property
    def fetch_config(self) -> FetchEventsConfig:
        """What this fetcher fetches, read from its loaded configuration."""
        return FetchEventsConfig.from_loaded(self._config)

    @property
    def sensor_mapping(self) -> PayloadTypeSensorMapping:
        """The sensors this fetcher records each supported payload type on."""
        config = self.fetch_config
        return PayloadTypeSensorMapping(import_sensor=config.import_sensor, export_sensor=config.export_sensor)

    @property
    def output_sensors(self) -> list[Sensor]:
        """The import and/or export capacity-limit sensors."""
        config = self.fetch_config
        return cast("list[Sensor]", self._resolve_sensors(config.import_sensor, config.export_sensor))

    def _compute(self, **_kwargs: object) -> list[dict[str, Any]]:
        from flexmeasures_openadr3.utils.ven_clients import VenClientRepository  # noqa: PLC0415 (ven_clients imports this module)

        ven_id = self.output_sensors[0].generic_asset_id
        ven_client = VenClientRepository().find_by_id(ven_id)
        if ven_client is None:
            msg = f"Asset {ven_id} is not an OpenADR VEN client."
            raise ValueError(msg)

        events = fetch_events(ven_client, self.fetch_config.targets)
        validate_no_overlapping_events(events)
        beliefs = event_payloads_to_beliefs(events, self.sensor_mapping, self.data_source)
        return [{"sensor": sensor, "data": tb.BeliefsDataFrame(sensor_beliefs)} for sensor, sensor_beliefs in beliefs.items()]


FETCH_EVENTS_AUTOMATION = AutomationHandler(
    type_id=FETCH_EVENTS_AUTOMATION_TYPE,
    display_name="OpenADR 3 polling",
    generator_class=OpenADREventFetcher,
    queue="ingestion",
    result_noun="capacity limit",
)


@dataclass(frozen=True, slots=True)
class FetchJobOutput:
    """What a finished fetch job reports for one sensor it recorded on."""

    sensor_id: int
    num_computed_beliefs: int
    num_recorded_beliefs: int

    @classmethod
    def list_from_job(cls, job: Job) -> list[FetchJobOutput]:
        """Read the outputs from a finished fetch job's result, which FlexMeasures reports as {"outputs": [...]}."""
        result = job.return_value()
        if not isinstance(result, dict) or not isinstance(result.get("outputs"), list):
            msg = f"Job {job.id} has no outputs in its result: {result!r}."
            raise TypeError(msg)
        return [
            cls(
                sensor_id=int(output["sensor"]),
                num_computed_beliefs=int(output["num-computed-beliefs"]),
                num_recorded_beliefs=int(output["num-recorded-beliefs"]),
            )
            for output in result["outputs"]
        ]

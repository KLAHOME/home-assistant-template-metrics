"""DataUpdateCoordinator for Grafana Metrics."""

import json
import logging
from collections.abc import Iterable
from datetime import timedelta
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import TemplateError
from homeassistant.helpers.template import Template
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from opentelemetry.metrics import CallbackOptions, Observation
from opentelemetry.sdk.metrics import Meter

from .const import (
    DEFAULT_JOB_LABEL,
    DOMAIN,
    GATE,
    INSTANCE_LABEL,
    JOB_LABEL,
    METER,
    METRIC_LABEL_INSTANCE,
    METRIC_LABEL_JOB,
    OPT_IN_METRIC,
    TEMPLATE_ATTRIBUTES,
    UPDATE_INTERVAL,
)

_LOGGER = logging.getLogger(__name__)


class TemplateMetricsCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Class to push metrics data."""

    def __init__(
        self,
        hass: HomeAssistant,
        config: Any,
    ) -> None:
        """Initialize."""
        self._config = config
        self.meter: Meter = hass.data[DOMAIN][METER]
        self.enabled = True
        self._opt_in_gauge = None
        self.last_update_success = True
        self._attributes: dict[str, Any] = {}
        self._series: dict[str, tuple[Observation, ...]] = {}
        self._gauges: set[str] = set()

        job_label = config.get(JOB_LABEL, DEFAULT_JOB_LABEL)
        if job_label:
            self._attributes[METRIC_LABEL_JOB] = job_label

        instance_label = config.get(INSTANCE_LABEL)
        if instance_label:
            self._attributes[METRIC_LABEL_INSTANCE] = instance_label

        update_interval = timedelta(seconds=config.get(UPDATE_INTERVAL, 60))
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=update_interval,
            always_update=False,
        )

    def set_enabled(self, enabled: bool, send_opt_out: bool = True) -> None:
        """Set the enabled state.

        Disabling stops every export. With send_opt_out (switch turned off by
        the user) the receiver gets ``opt_in=0`` exactly once; restoring a
        saved off state after a restart sends nothing.
        """
        was_enabled = self.enabled
        self.enabled = enabled
        gate = self.hass.data[DOMAIN].get(GATE)
        if enabled:
            if gate is not None:
                gate.enable()
            if not was_enabled:
                self._set_opt_in(1)
        else:
            opt_out = send_opt_out and was_enabled
            if opt_out:
                self._set_opt_in(0)
            if gate is not None:
                gate.disable(send_opt_out=opt_out)
            self._series = {}
        _LOGGER.debug(f"Metrics set to {'' if enabled else 'not'} enabled")
        # Notify listeners immediately so entities re-evaluate their state
        self.async_set_updated_data(
            {
                "success": True,
                "data": {},
                "enabled": self.enabled,
            }
        )

    def _set_opt_in(self, value: int) -> None:
        """Export whether telemetry is enabled (1) or was just disabled (0)."""
        if self._opt_in_gauge is None:
            self._opt_in_gauge = self.meter.create_gauge(
                OPT_IN_METRIC, description="HA template metrics opt-in"
            )
        gauge = self._opt_in_gauge
        if self._attributes:
            gauge.set(value, attributes=dict(self._attributes))
        else:
            gauge.set(value)

    def _ensure_gauge(self, name: str) -> None:
        if name in self._gauges:
            return
        self.meter.create_observable_gauge(
            name,
            callbacks=[lambda options, name=name: self._observe(name, options)],
            description=f"HA {name}",
        )
        self._gauges.add(name)

    def _observe(self, name: str, _options: CallbackOptions) -> Iterable[Observation]:
        return self._series.get(name, ())

    def _evaluate_metric(self, metric: dict[str, Any]) -> tuple[Any, list[Observation]]:
        try:
            template = Template(metric["template"], self.hass)
            rendered_value = template.async_render()
            if rendered_value is None:
                _LOGGER.error(f"Template for {metric['name']} returned None")
                raise UpdateFailed(f"Template {metric['name']} returned None")

            base_attributes = self._render_metric_attributes(metric)

            series_entries = self._extract_series_entries(
                rendered_value, metric["name"]
            )
            if series_entries is None:
                float_value = self._coerce_to_float(rendered_value, metric["name"])
                _LOGGER.debug("Updated metric %s: %s", metric["name"], float_value)
                return float_value, [Observation(float_value, base_attributes or None)]

            values: list[dict[str, Any]] = []
            observations: list[Observation] = []
            for index, series_entry in enumerate(series_entries):
                float_value = self._coerce_to_float(
                    series_entry["value"],
                    metric["name"],
                    series_index=index,
                )
                entry_attributes = dict(base_attributes)
                entry_attributes.update(series_entry["attributes"])
                observations.append(Observation(float_value, entry_attributes or None))
                values.append({"value": float_value, "attributes": entry_attributes})
                _LOGGER.debug(
                    "Updated metric %s series %s: %s",
                    metric["name"],
                    entry_attributes,
                    float_value,
                )
            return values, observations
        except TemplateError as err:
            _LOGGER.error(f"Template {metric} is invalid: {err}")
            raise UpdateFailed(f"Template {metric} is invalid: {err}")

    async def _async_setup(self):
        """Set up the coordinator

        This is the place to set up your coordinator,
        or to load data, that only needs to be loaded once.

        This method will be called automatically during
        coordinator.async_config_entry_first_refresh.
        """
        # Try to login to push endpoint to verify credentials.

    def _normalize_attribute_value(self, value: Any) -> Any:
        """Normalize template output for use as an attribute."""
        if isinstance(value, str):
            stripped_value = value.strip()
            if not stripped_value:
                return ""
            if stripped_value[0] in ("[", "{"):
                try:
                    return json.loads(stripped_value)
                except json.JSONDecodeError:
                    return value
            return value
        return value

    def _render_metric_attributes(self, metric: dict[str, Any]) -> dict[str, Any]:
        """Render configured default attributes for a metric."""
        metric_attributes = dict(self._attributes)
        custom_attribute_templates = metric.get(TEMPLATE_ATTRIBUTES, {})
        if custom_attribute_templates:
            for (
                attribute_name,
                attribute_template,
            ) in custom_attribute_templates.items():
                rendered_attribute = Template(
                    attribute_template, self.hass
                ).async_render()
                if rendered_attribute is None:
                    _LOGGER.error(
                        "Template for attribute %s of %s returned None",
                        attribute_name,
                        metric["name"],
                    )
                    raise UpdateFailed(
                        f"Template attribute {attribute_name} returned None for {metric['name']}"
                    )
                metric_attributes[attribute_name] = self._normalize_attribute_value(
                    rendered_attribute
                )
        return metric_attributes

    def _extract_series_entries(
        self, rendered_value: Any, metric_name: str
    ) -> list[dict[str, Any]] | None:
        """Interpret the template output as optional multi-series data."""
        candidate = rendered_value
        if isinstance(candidate, str):
            stripped_value = candidate.strip()
            if not stripped_value:
                return None
            if stripped_value[0] in ("[", "{"):
                try:
                    candidate = json.loads(stripped_value)
                except json.JSONDecodeError as err:
                    _LOGGER.error(
                        "Template for %s returned invalid JSON payload: %s",
                        metric_name,
                        stripped_value,
                    )
                    raise UpdateFailed(
                        f"Template {metric_name} returned invalid JSON payload"
                    ) from err
        if isinstance(candidate, dict):
            candidate = [candidate]
        if isinstance(candidate, list):
            entries: list[dict[str, Any]] = []
            for index, entry in enumerate(candidate):
                if not isinstance(entry, dict):
                    raise UpdateFailed(
                        f"Template {metric_name} returned invalid entry at index {index}"
                    )
                if "value" not in entry:
                    raise UpdateFailed(
                        f"Template {metric_name} entry {index} missing 'value'"
                    )
                attributes = entry.get("attributes", {})
                if attributes is None:
                    attributes = {}
                if not isinstance(attributes, dict):
                    raise UpdateFailed(
                        f"Template {metric_name} entry {index} attributes must be a mapping"
                    )
                normalized_attributes = {
                    key: self._normalize_attribute_value(val)
                    for key, val in attributes.items()
                }
                entries.append(
                    {"value": entry["value"], "attributes": normalized_attributes}
                )
            return entries
        return None

    def _coerce_to_float(
        self,
        raw_value: Any,
        metric_name: str,
        *,
        series_index: int | None = None,
    ) -> float:
        """Ensure template output can be exported as a numeric metric."""
        try:
            return float(raw_value)
        except (TypeError, ValueError) as err:
            context = f" entry {series_index}" if series_index is not None else ""
            _LOGGER.error(
                "Invalid numeric value for %s%s: %s",
                metric_name,
                context,
                raw_value,
            )
            raise UpdateFailed(
                f"Invalid numeric value for {metric_name}{context}: {raw_value}"
            ) from err

    async def _async_update_data(self) -> dict[str, Any]:
        """Push metrics to endpoint."""
        if not self.enabled:
            _LOGGER.debug("Push disabled, skipping metrics push")
            return {"success": True, "data": {}, "enabled": False}

        try:
            self._set_opt_in(1)
            metrics_data: dict[str, Any] = {}
            series: dict[str, list[Observation]] = {}
            failed: set[str] = set()
            first_error: Exception | None = None
            for metric in self._config["metrics"]:
                self._ensure_gauge(metric["name"])
                try:
                    value, observations = self._evaluate_metric(metric)
                except Exception as err:  # noqa: BLE001
                    _LOGGER.error(f"Error updating metric {metric['name']}: {err}")
                    failed.add(metric["name"])
                    first_error = first_error or err
                    continue
                metrics_data[metric["name"]] = value
                series.setdefault(metric["name"], []).extend(observations)

            self._series = {
                name: tuple(observations)
                for name, observations in series.items()
                if name not in failed
            }
            if first_error is not None:
                raise first_error

            self.last_update_success = True
            return {"success": True, "data": metrics_data, "enabled": True}
        except Exception as err:  # noqa: BLE001
            self.last_update_success = False
            _LOGGER.error(f"Error updating metrics: {err}")
            raise UpdateFailed(f"Failed to update metrics: {err}")

    async def async_request_refresh(self) -> None:
        """Request a refresh and always notify listeners to re-evaluate.

        Ensures entities depending on coordinator state (like the binary sensor)
        update their state even when a refresh fails due to an exception.
        """
        try:
            await super().async_request_refresh()
        finally:
            # Always notify listeners so CoordinatorEntity entities re-evaluate
            self.async_update_listeners()

"""Tests for the Filter sensor's idle recalculation timer."""

from datetime import timedelta
from unittest.mock import patch

from freezegun import freeze_time
import pytest
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_fire_time_changed,
    get_fixture_path,
)

from homeassistant import config as hass_config
from homeassistant.components.filter.const import DOMAIN
from homeassistant.components.recorder import Recorder
from homeassistant.const import SERVICE_RELOAD, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant, State
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

SOURCE = "sensor.test_monitored"
FILTER = "sensor.test_filter"


@pytest.fixture
async def yaml_filter(recorder_mock: Recorder, hass: HomeAssistant) -> None:
    """Set up a YAML filter with idle recalculation."""
    assert await async_setup_component(
        hass,
        "sensor",
        {
            "sensor": {
                "platform": "filter",
                "name": "test filter",
                "entity_id": SOURCE,
                "filters": [
                    {
                        "filter": "lowpass",
                        "time_constant": 10,
                        "precision": 2,
                        "max_sub_interval": {"minutes": 1},
                    }
                ],
            }
        },
    )
    await hass.async_block_till_done()


@pytest.mark.usefixtures("yaml_filter")
@pytest.mark.parametrize(
    ("source_value", "expected_state"),
    [
        pytest.param(STATE_UNKNOWN, STATE_UNKNOWN, id="unknown"),
        pytest.param(STATE_UNAVAILABLE, STATE_UNAVAILABLE, id="unavailable"),
        pytest.param("invalid", "11.0", id="non_numeric"),
        pytest.param("nan", "11.0", id="nan"),
        pytest.param("inf", "11.0", id="infinite"),
    ],
)
async def test_invalid_source_pauses_timer(
    hass: HomeAssistant, source_value: str, expected_state: str
) -> None:
    """Pause idle updates on invalid readings and resume on the next valid reading."""
    with freeze_time(dt_util.utcnow()) as freezer:
        hass.states.async_set(SOURCE, 10)
        hass.states.async_set(SOURCE, 20)
        await hass.async_block_till_done()
        assert hass.states.get(FILTER).state == "11.0"

        freezer.tick(10)
        hass.states.async_set(SOURCE, source_value)
        await hass.async_block_till_done()
        assert hass.states.get(FILTER).state == expected_state
        last_reported = hass.states.get(FILTER).last_reported

        freezer.tick(51)
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
        assert hass.states.get(FILTER).state == expected_state
        assert hass.states.get(FILTER).last_reported == last_reported

        hass.states.async_set(SOURCE, 20)
        await hass.async_block_till_done()
        assert hass.states.get(FILTER).state == "11.9"

        freezer.tick(61)
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
        assert hass.states.get(FILTER).state == "12.71"


@pytest.mark.usefixtures("yaml_filter")
async def test_removed_source_cancels_pending_timer(hass: HomeAssistant) -> None:
    """A recovered source starts a new interval when the source was removed."""
    with freeze_time(dt_util.utcnow()) as freezer:
        hass.states.async_set(SOURCE, 10)
        hass.states.async_set(SOURCE, 20)
        await hass.async_block_till_done()

        freezer.tick(10)
        assert hass.states.async_remove(SOURCE)
        await hass.async_block_till_done()
        assert hass.states.get(FILTER).state == STATE_UNKNOWN

        freezer.tick(10)
        hass.states.async_set(SOURCE, 20)
        await hass.async_block_till_done()
        assert hass.states.get(FILTER).state == "11.9"

        freezer.tick(41)
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
        assert hass.states.get(FILTER).state == "11.9"

        freezer.tick(20)
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
        assert hass.states.get(FILTER).state == "12.71"


@pytest.mark.usefixtures("recorder_mock")
async def test_time_throttle_rearms_when_a_timer_sample_is_skipped(
    hass: HomeAssistant,
) -> None:
    """An idle callback inside the throttle window still schedules the next one."""
    with freeze_time(dt_util.utcnow()) as freezer:
        assert await async_setup_component(
            hass,
            "sensor",
            {
                "sensor": {
                    "platform": "filter",
                    "name": "test filter",
                    "entity_id": SOURCE,
                    "filters": [
                        {
                            "filter": "time_throttle",
                            "window_size": {"minutes": 2},
                            "max_sub_interval": {"seconds": 30},
                        }
                    ],
                }
            },
        )
        await hass.async_block_till_done()
        hass.states.async_set(SOURCE, "first")

        freezer.tick(10)
        hass.states.async_set(SOURCE, "second")
        await hass.async_block_till_done()
        assert hass.states.get(FILTER).state == "first"

        freezer.tick(31)
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
        assert hass.states.get(FILTER).state == "first"

        freezer.tick(80)
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
        assert hass.states.get(FILTER).state == "second"


@pytest.mark.usefixtures("yaml_filter")
async def test_yaml_reload_removes_old_timer(hass: HomeAssistant) -> None:
    """The YAML reload service cancels the removed entity's pending callback."""
    with patch(
        "homeassistant.components.filter.sensor.async_call_later", autospec=True
    ) as schedule:
        hass.states.async_set(SOURCE, 10)
        await hass.async_block_till_done()
        schedule.assert_called_once()
        cancel = schedule.return_value
        cancel.assert_not_called()

        yaml_path = get_fixture_path("configuration.yaml", DOMAIN)
        with patch.object(hass_config, "YAML_CONFIG_FILE", yaml_path):
            await hass.services.async_call(DOMAIN, SERVICE_RELOAD, {}, blocking=True)
            await hass.async_block_till_done()

    cancel.assert_called_once_with()
    assert hass.states.get(FILTER) is None
    assert hass.states.get("sensor.filtered_realistic_humidity") is not None


@pytest.mark.usefixtures("recorder_mock")
async def test_config_entry_reload_replaces_timer(hass: HomeAssistant) -> None:
    """Reload uses the new interval and does not duplicate the replayed sample."""
    now = dt_util.utcnow()
    with freeze_time(now) as freezer:
        hass.states.async_set(SOURCE, 20)
        history = {
            SOURCE: [
                State(SOURCE, "10", last_updated=now - timedelta(minutes=1)),
                hass.states.get(SOURCE),
            ]
        }
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="Test filter",
            options={
                "name": "Test filter",
                "entity_id": SOURCE,
                "filter": "lowpass",
                "window_size": 2,
                "time_constant": 10,
                "precision": 2,
                "max_sub_interval": {"minutes": 1},
            },
        )
        entry.add_to_hass(hass)

        with patch(
            "homeassistant.components.recorder.history.get_last_state_changes",
            return_value=history,
        ):
            assert await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()
            assert hass.states.get(FILTER).state == "11.0"

            freezer.tick(30)
            hass.config_entries.async_update_entry(
                entry, options={**entry.options, "max_sub_interval": {"minutes": 2}}
            )
            assert await hass.config_entries.async_reload(entry.entry_id)
            await hass.async_block_till_done()

        assert hass.states.get(FILTER).state == "11.0"

        freezer.tick(31)
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
        assert hass.states.get(FILTER).state == "11.0"

        freezer.tick(90)
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
        assert hass.states.get(FILTER).state == "11.9"

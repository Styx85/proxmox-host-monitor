"""Tests for Btrfs pools, alerts and disk removal from Home Assistant."""

from copy import deepcopy

import pytest
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_capture_events,
)

from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er, issue_registry as ir
from homeassistant.setup import async_setup_component

from custom_components.proxmox_host_monitor.const import (
    CONF_REBOOT_BUTTON,
    CONF_WEBHOOK_ID,
    DOMAIN,
    EVENT_ALERT,
)
from custom_components.proxmox_host_monitor.repairs import async_create_fix_flow

WEBHOOK_ID = "test_webhook"
GB = 1000**3
UUID = "ecdb9557"

GOOD = {"name": "sda", "model": "ST4000", "serial": "GOOD", "status": "ok", "problems": []}
BAD = {
    "name": "sde",
    "model": "WD1001",
    "serial": "BAD",
    "status": "critical",
    "pending_sectors": 1414,
    "problems": [{"code": "pending_sectors", "severity": "critical", "value": 1414}],
}


def _pool(missing: int = 0, balance: bool = False, operations=None, free=6000 * GB):
    return {
        "uuid": UUID,
        "mount": "/mnt/storage",
        "label": "storage",
        "size": 11000 * GB,
        "used": 900 * GB,
        "free": free,
        "profiles": ["raid1"],
        "balance_running": balance,
        "operations": operations or [],
        "devices": [
            {"devid": 1, "name": "sda", "serial": "GOOD", "missing_after_removal": 0},
            {"devid": 6, "name": "sde", "serial": "BAD", "missing_after_removal": missing},
        ],
    }


@pytest.fixture
async def entry(hass: HomeAssistant) -> MockConfigEntry:
    """Set up the integration."""
    hass.states.async_set("button.pve_reboot", "unknown")
    assert await async_setup_component(hass, "http", {})
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=1,
        unique_id=DOMAIN,
        data={CONF_REBOOT_BUTTON: "button.pve_reboot", CONF_WEBHOOK_ID: WEBHOOK_ID},
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


@pytest.fixture
async def report(hass, hass_client_no_auth):
    """Send a report and return the response."""

    async def _report(payload):
        client = await hass_client_no_auth()
        resp = await client.post(f"/api/webhook/{WEBHOOK_ID}", json=payload)
        await hass.async_block_till_done()
        return await resp.json()

    return _report


def _issue(hass: HomeAssistant, issue_id: str) -> ir.IssueEntry | None:
    return ir.async_get(hass).async_get_issue(DOMAIN, issue_id)


def _state(hass: HomeAssistant, domain: str, unique_id: str):
    entity_id = er.async_get(hass).async_get_entity_id(domain, DOMAIN, unique_id)
    assert entity_id is not None, unique_id
    return hass.states.get(entity_id)


async def test_pool_entities(hass, entry, report):
    """A pool gets free space, usage and operation entities."""
    await report({"disks": [GOOD, BAD], "pools": [_pool(balance=True)]})

    assert float(_state(hass, "sensor", f"pool_{UUID}_free").state) == 6000
    assert _state(hass, "sensor", f"pool_{UUID}_used_percentage").state == "13.0"
    assert _state(hass, "binary_sensor", f"pool_{UUID}_operation").state == "on"
    assert _state(hass, "binary_sensor", "disk_BAD_removable").state == "on"


async def test_failing_disk_alerts_once(hass, entry, report):
    """A critical disk raises a fixable issue and one alert event."""
    events = async_capture_events(hass, EVENT_ALERT)
    await report({"disks": [GOOD, BAD], "pools": [_pool()]})
    await report({"disks": [GOOD, BAD], "pools": [_pool()]})

    issue = _issue(hass, "disk_failing_BAD")
    assert issue.translation_key == "disk_failing_removable"
    assert issue.is_fixable
    assert issue.severity is ir.IssueSeverity.ERROR
    assert [event.data["type"] for event in events] == ["disk_failing"]
    assert events[0].data["removable"] is True
    assert events[0].data["problems"] == ["pending_sectors: 1414"]

    healthy = deepcopy(BAD) | {"status": "ok", "problems": []}
    await report({"disks": [GOOD, healthy], "pools": [_pool()]})
    assert _issue(hass, "disk_failing_BAD") is None


async def test_hot_disk_is_not_called_failing(hass, entry, report):
    """Heat alone never asks for a replacement; other critical problems still do."""
    events = async_capture_events(hass, EVENT_ALERT)
    heat = {"code": "temperature", "severity": "critical", "value": 72}
    warning = {"code": "crc_errors", "severity": "warning", "value": 5}
    hot = BAD | {"temperature": 72, "problems": [heat, warning]}
    # Removing the disk is not possible, which used to recommend buying a new one.
    pools = [_pool(missing=235 * GB)]
    await report({"disks": [GOOD, hot], "pools": pools})
    await report({"disks": [GOOD, hot], "pools": pools})

    issue = _issue(hass, "disk_too_hot_BAD")
    assert issue.translation_key == "disk_too_hot"
    assert _issue(hass, "disk_failing_BAD") is None
    assert not issue.is_fixable
    assert [event.data["type"] for event in events] == ["disk_too_hot"]
    assert events[0].data["temperature"] == 72
    assert "recommended_gb" not in events[0].data

    # Ignoring the heat must not hide a failure that follows.
    ir.async_ignore_issue(hass, DOMAIN, "disk_too_hot_BAD", True)
    failing = hot | {"problems": [heat, *BAD["problems"]]}
    await report({"disks": [GOOD, failing], "pools": pools})
    assert _issue(hass, "disk_failing_BAD").translation_key == "disk_failing_no_space"
    assert _issue(hass, "disk_failing_BAD").dismissed_version is None
    assert _issue(hass, "disk_too_hot_BAD") is None
    assert [event.data["type"] for event in events] == ["disk_too_hot", "disk_failing"]

    cool = BAD | {"status": "ok", "problems": []}
    await report({"disks": [GOOD, cool], "pools": pools})
    assert _issue(hass, "disk_failing_BAD") is None


@pytest.mark.parametrize(
    ("pool", "key", "fixable"),
    [
        (_pool(balance=True), "disk_failing_wait", False),
        (_pool(missing=250 * GB), "disk_failing_no_space", False),
    ],
)
async def test_failing_disk_not_removable(hass, entry, report, pool, key, fixable):
    """Without space or during a balance the disk cannot be removed yet."""
    events = async_capture_events(hass, EVENT_ALERT)
    await report({"disks": [GOOD, BAD], "pools": [pool]})
    issue = _issue(hass, "disk_failing_BAD")
    assert issue.translation_key == key
    assert issue.is_fixable is fixable
    if key == "disk_failing_no_space":
        assert issue.translation_placeholders["missing"] == "250"
        assert issue.translation_placeholders["recommended"] == "500"
        assert events[0].data["recommended_gb"] == 500


async def test_failing_disk_in_two_disk_mirror(hass, entry, report):
    """A two-disk mirror asks for a replacement as large as the data needs, not the bytes missing."""
    events = async_capture_events(hass, EVENT_ALERT)
    pool = _pool(missing=120 * GB)
    # 240 GB SSD with 40 GB of data next to a 120 GB SSD.
    pool["devices"][1] |= {"size": 240 * GB, "replacement_size": 42 * GB}
    await report({"disks": [GOOD, BAD], "pools": [pool]})
    issue = _issue(hass, "disk_failing_BAD")
    assert issue.translation_key == "disk_failing_no_space"
    assert issue.translation_placeholders["needed"] == "42"
    # Not smaller than the failing disk, rounded to a size that is sold.
    assert issue.translation_placeholders["recommended"] == "250"
    assert events[0].data["needed_gb"] == 42
    assert events[0].data["recommended_gb"] == 250


async def test_failing_disk_outside_pool(hass, entry, report):
    """A failing disk without a pool gets a plain issue."""
    await report({"disks": [BAD]})
    assert _issue(hass, "disk_failing_BAD").translation_key == "disk_failing"


async def test_removal_flow(hass, entry, report):
    """Confirming the repair queues the removal and follows its progress."""
    events = async_capture_events(hass, EVENT_ALERT)
    await report({"disks": [GOOD, BAD], "pools": [_pool()]})

    flow = await async_create_fix_flow(
        hass,
        "disk_failing_BAD",
        {"entry_id": entry.entry_id, "serial": "BAD", "pool": UUID},
    )
    flow.hass = hass
    result = await flow.async_step_init()
    assert result["step_id"] == "confirm_removal"
    assert result["description_placeholders"]["pool"] == "/mnt/storage"
    assert result["description_placeholders"]["problems"] == "pending_sectors: 1414"
    result = await flow.async_step_confirm_removal({})
    assert result["type"] is FlowResultType.CREATE_ENTRY

    # The reboot report tells the host to fetch the command.
    assert (await report({"required": False}))["pending_commands"] is True

    # The disk report delivers it until the host confirms it. The result of an
    # earlier attempt is not taken for the new one.
    old = [{"action": "btrfs_remove", "serial": "BAD", "state": "failed"}]
    for _ in range(2):
        response = await report({"disks": [GOOD, BAD], "pools": [_pool(operations=old)]})
        (command,) = response["commands"]
        assert command | {"id": ""} == {
            "action": "btrfs_remove", "serial": "BAD", "pool": UUID, "id": ""
        }
        assert _issue(hass, "disk_failing_BAD") is None

    # The confirmation got lost, but the removal is running.
    running = [{"action": "btrfs_remove", "serial": "BAD", "state": "running"}]
    response = await report({"disks": [GOOD, BAD], "pools": [_pool(operations=running)]})
    assert "commands" not in response
    assert _state(hass, "binary_sensor", f"pool_{UUID}_operation").state == "on"
    done = [{"action": "btrfs_remove", "serial": "BAD", "state": "done"}]
    removed = _pool(operations=done)
    removed["devices"] = removed["devices"][:1]
    await report({"disks": [GOOD, BAD], "pools": [removed]})

    # The disk is still connected and failing, now outside the pool.
    assert _issue(hass, "disk_failing_BAD").translation_key == "disk_failing"

    assert [event.data["type"] for event in events] == [
        "disk_failing",
        "removal_requested",
        "removal_started",
        "removal_finished",
    ]


async def test_rejected_removal(hass, entry, report):
    """A removal the host refuses raises an issue and the failure issue returns."""
    await report({"disks": [GOOD, BAD], "pools": [_pool()]})
    flow = await async_create_fix_flow(
        hass,
        "disk_failing_BAD",
        {"entry_id": entry.entry_id, "serial": "BAD", "pool": UUID},
    )
    flow.hass = hass
    await flow.async_step_confirm_removal({})
    await report({"disks": [GOOD, BAD], "pools": [_pool()]})

    await report(
        {
            "disks": [GOOD, BAD],
            "pools": [_pool(balance=True)],
            "command_results": [
                {"action": "btrfs_remove", "serial": "BAD", "result": "a balance is running"}
            ],
        }
    )
    assert (await report({"required": False}))["pending_commands"] is False
    failed = _issue(hass, "removal_failed_BAD")
    assert failed.translation_placeholders["reason"] == "a balance is running"
    assert _issue(hass, "disk_failing_BAD").translation_key == "disk_failing_wait"


async def test_pool_space_low(hass, entry, report):
    """A nearly full pool raises a warning and one event."""
    events = async_capture_events(hass, EVENT_ALERT)
    await report({"disks": [GOOD], "pools": [_pool(free=50 * GB)]})
    issue = _issue(hass, f"pool_space_low_{UUID}")
    assert issue.severity is ir.IssueSeverity.WARNING
    assert issue.translation_placeholders["free"] == "50"
    assert [event.data["type"] for event in events] == ["pool_space_low"]

    await report({"disks": [GOOD], "pools": [_pool()]})
    assert _issue(hass, f"pool_space_low_{UUID}") is None


async def test_invalid_pools(hass, entry, report):
    """Malformed pool reports are rejected."""
    assert "error" in await report({"disks": [GOOD], "pools": [{"mount": "/x"}]})


async def test_removable_added_with_later_pool(hass, entry, report):
    """Disks known before their pool still get the removable sensor."""
    await report({"disks": [GOOD, BAD]})
    assert (
        er.async_get(hass).async_get_entity_id("binary_sensor", DOMAIN, "disk_BAD_removable")
        is None
    )
    await report({"disks": [GOOD, BAD], "pools": [_pool()]})
    assert _state(hass, "binary_sensor", "disk_BAD_removable").state == "on"
    assert _state(hass, "binary_sensor", "disk_GOOD_removable").state == "on"


async def test_pool_lists_critical_and_warning_disks(hass, entry, report):
    """The pool shows which of its disks are critical and which have warnings."""
    warn = {
        "name": "sdd",
        "model": "WD400EB",
        "serial": "WARN",
        "status": "warning",
        "problems": [{"code": "reallocated_sectors", "severity": "warning", "value": 9}],
    }
    other = {"name": "sdx", "model": "X", "serial": "OTHER", "status": "critical", "problems": []}
    pool = _pool()
    pool["devices"].append({"devid": 4, "name": "sdd", "serial": "WARN", "missing_after_removal": 0})
    await report({"disks": [GOOD, BAD, warn, other], "pools": [pool]})

    problem = _state(hass, "binary_sensor", f"pool_{UUID}_problem")
    assert problem.state == "on"
    assert problem.attributes["critical"] == ["sde"]
    assert problem.attributes["warning"] == ["sdd"]
    assert problem.attributes["problems"] == [
        "sde pending_sectors: 1414",
        "sdd reallocated_sectors: 9",
    ]
    assert _state(hass, "sensor", f"pool_{UUID}_health").state == "critical"

    healthy = deepcopy(BAD) | {"status": "ok", "problems": []}
    await report({"disks": [GOOD, healthy, warn, other], "pools": [pool]})
    assert _state(hass, "sensor", f"pool_{UUID}_health").state == "warning"
    assert _state(hass, "binary_sensor", f"pool_{UUID}_problem").attributes["critical"] == []


async def test_pool_and_operation_reasons(hass, entry, report):
    """Pool health and operations carry the event with the reason as context."""
    from custom_components.proxmox_host_monitor.const import (
        EVENT_HEALTH_STATUS,
        EVENT_OPERATION,
    )
    from custom_components.proxmox_host_monitor.logbook import async_describe_events

    health = async_capture_events(hass, EVENT_HEALTH_STATUS)
    operations = async_capture_events(hass, EVENT_OPERATION)
    pool = _pool(balance=True) | {"balance_progress": 50}
    await report({"disks": [GOOD, BAD], "pools": [pool]})
    await report({"disks": [GOOD, BAD], "pools": [pool | {"balance_progress": 60}]})

    # One event for the host, one for the pool; progress alone announces nothing.
    assert sorted(event.data["scope"] for event in health) == ["Btrfs storage", "Proxmox"]
    assert len(operations) == 1
    pool_event = next(event for event in health if event.data["scope"] == "Btrfs storage")
    assert pool_event.data["critical"] == ["sde"]

    problem = _state(hass, "binary_sensor", f"pool_{UUID}_problem")
    assert problem.context.id == pool_event.context.id
    running = _state(hass, "binary_sensor", f"pool_{UUID}_operation")
    assert running.context.id == operations[0].context.id
    assert running.attributes["operation"] == "balance"
    assert _state(hass, "sensor", f"pool_{UUID}_operation").state == "balance"
    assert _state(hass, "sensor", f"pool_{UUID}_progress").state == "60"
    assert _state(hass, "sensor", f"pool_{UUID}_health").attributes["critical"] == ["sde"]

    described = {}
    hass.config.language = "de"
    async_describe_events(hass, lambda domain, event_type, fn: described.update({event_type: fn}))
    assert described[EVENT_HEALTH_STATUS](pool_event)["message"] == "Zustand kritisch: kritisch: sde"
    assert described[EVENT_OPERATION](operations[0])["message"] == "Balance läuft (50 % erledigt)"

    done = _pool()
    await report({"disks": [GOOD, BAD], "pools": [done]})
    assert [event.data["operation"] for event in operations] == ["balance", "idle"]
    assert described[EVENT_OPERATION](operations[1])["message"] == "kein Vorgang mehr"


async def test_reasons_after_restart(hass, entry, report):
    """After a restart the restored problems are announced again."""
    from custom_components.proxmox_host_monitor.const import EVENT_HEALTH_STATUS

    await report({"disks": [GOOD, BAD], "pools": [_pool()]})
    health = async_capture_events(hass, EVENT_HEALTH_STATUS)
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    assert sorted(event.data["scope"] for event in health) == ["Btrfs storage", "Proxmox"]
    problem = _state(hass, "binary_sensor", f"pool_{UUID}_problem")
    pool_event = next(event for event in health if event.data["scope"] == "Btrfs storage")
    assert problem.context.id == pool_event.context.id

    # The reason shows up in the activity of the pool health sensor and device.
    health_sensor = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"pool_{UUID}_health")
    assert pool_event.data["entity_id"] == health_sensor
    assert pool_event.data["device_id"] == er.async_get(hass).async_get(health_sensor).device_id

    from custom_components.proxmox_host_monitor.logbook import async_describe_events

    described = {}
    async_describe_events(hass, lambda domain, event_type, fn: described.update({event_type: fn}))
    assert described[EVENT_HEALTH_STATUS](pool_event)["entity_id"] == health_sensor


@pytest.mark.parametrize(
    ("result_scrub", "result"),
    [
        ({"status": "finished", "errors": 0, "corrected": 0, "uncorrectable": 0}, "ok"),
        ({"status": "finished", "errors": 3, "corrected": 3, "uncorrectable": 0}, "repaired"),
        ({"status": "finished", "errors": 2, "corrected": 0, "uncorrectable": 2}, "uncorrectable"),
        ({"status": "aborted", "errors": 0, "corrected": 0, "uncorrectable": 0}, "aborted"),
    ],
)
async def test_scrub_finished(hass, entry, report, result_scrub, result):
    """A running scrub shows as operation and is announced once when it ends."""
    from custom_components.proxmox_host_monitor.logbook import async_describe_events

    events = async_capture_events(hass, EVENT_ALERT)
    running = _pool() | {"scrub": {"last": 1792960610.0, "status": "running", "progress": 10.2}}
    await report({"disks": [GOOD], "pools": [running]})
    assert _state(hass, "sensor", f"pool_{UUID}_operation").state == "scrub"
    assert _state(hass, "sensor", f"pool_{UUID}_progress").state == "10.2"

    done = _pool() | {"scrub": {"last": 1792960610.0, "duration": 4380, **result_scrub}}
    await report({"disks": [GOOD], "pools": [done]})
    await report({"disks": [GOOD], "pools": [done]})
    finished = [event for event in events if event.data["type"] == "scrub_finished"]
    assert len(finished) == 1
    assert finished[0].data["result"] == result
    assert finished[0].data["pool"] == "/mnt/storage"
    assert _state(hass, "sensor", f"pool_{UUID}_operation").state == "idle"

    described = {}
    hass.config.language = "de"
    async_describe_events(hass, lambda domain, event_type, fn: described.update({event_type: fn}))
    assert described[EVENT_ALERT](finished[0])["message"].startswith("Scrub von /mnt/storage fertig: ")


async def test_old_scrub_not_announced(hass, entry, report):
    """The result of a scrub that ended before the first report is not announced."""
    events = async_capture_events(hass, EVENT_ALERT)
    old = _pool() | {"scrub": {"last": 1700000000.0, "status": "finished", "errors": 0}}
    await report({"disks": [GOOD], "pools": [old]})
    await report({"disks": [GOOD], "pools": [old]})
    assert not [event for event in events if event.data["type"] == "scrub_finished"]

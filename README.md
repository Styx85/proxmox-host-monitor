<p align="center">
  <img src="custom_components/proxmox_host_monitor/brand/icon@2x.png" alt="Proxmox Host Monitor icon" width="160">
</p>

# Proxmox Host Monitor

Home Assistant integration that watches a Proxmox VE host from the inside: pending reboots, disk health and Btrfs storage, including removing a failing disk from Home Assistant.

It complements the core [Proxmox VE integration](https://www.home-assistant.io/integrations/proxmoxve/), which reads the Proxmox API. Proxmox Host Monitor covers what the API does not show, using two small scripts on the host that report to Home Assistant through a local webhook.

Proxmox Host Monitor replaces **Proxmox Reboot Update**. An existing installation is imported automatically, see [Migrating from Proxmox Reboot Update](#migrating-from-proxmox-reboot-update).

## Features

**Reboot management**

- Shows a pending host reboot in Home Assistant's normal Updates UI.
- Detects a newer installed kernel than the running one, and `/var/run/reboot-required`. A kernel pinned with `proxmox-boot-tool kernel pin` is respected: newer kernels that will not boot do not ask for a reboot.
- Installing the update presses the Proxmox VE reboot button and shows progress until the host reports back (at most 30 minutes).
- A repair issue lets you select a new reboot button if the configured one disappears.

**Container updates**

- One update entity per LXC container: pending packages (`apt-get dist-upgrade`, including third-party repositories) and, for containers installed with the [Proxmox VE community scripts](https://community-scripts.org), the installed and the latest app version. The latest version is the one the community script would install, so pinned versions (for example Immich) are respected.
- Installing makes a restore point, upgrades the packages and runs the community scripts' `update` without questions. The restore point is a snapshot (`phm_<date>`); containers with bind mounts cannot be snapshotted, they get a protected `vzdump` backup on the backup storage with the most free space instead (or the one in `/etc/proxmox-host-monitor/backup-storage`). The previous update's restore point is deleted afterwards, the new one is kept. The packages are downloaded before the restore point is made; when updates fail repeatedly, only the first and the latest restore point are kept.
- A failed update raises a repair issue that rolls the container back (`pct rollback` or `pct restore`). Bind mounts are not part of the restore point.
- Checked every 6 hours, with the package lists refreshed once a day; a repair issue tells you when no report has arrived for 13 hours. The host picks up an install within 5 minutes. Stopped containers are unavailable, and so are containers without `apt` (for example Arch Linux or Alpine). Virtual machines are not covered.

**Disk health**

- One device per disk (by serial number) with a problem sensor, health and the relevant SMART values: temperature, pending, reallocated and uncorrectable sectors, CRC errors, command timeouts, power-on time, NVMe wear and media errors.
- General disk information: capacity, power-on time in days (SMART counts running hours, not the age since manufacture), power cycles, start/stop and load cycles, time since the last self-test (with its result), and as attributes of the health sensor the device path, model family, firmware, interface, rotation rate or SSD, form factor and the Btrfs filesystem the disk belongs to.
- Btrfs device error counters per disk.
- Summary entities `Disk problem` and `Disk health` on the Proxmox node.
- New disks appear automatically. Disks that are no longer reported become unavailable and can be deleted from the device page.
- smartd warnings are reported immediately, everything else every 15 minutes. Disks in standby are not woken up and keep their last values.
- A disk that stops responding raises a repair issue and an alert, and keeps the summary from becoming OK. If you removed it on purpose, delete its device.

The evaluation is deliberately strict:

| Health | Triggered by |
|---|---|
| critical | SMART failed, failure predicted, pending sectors still pending after 24 hours, offline uncorrectable sectors, reported uncorrectable errors, Btrfs device errors, NVMe critical warning, media errors or spare below threshold, temperature ≥ 55 °C (SSDs: 70 °C) |
| warning | pending sectors (some SSDs report them for a few minutes while rewriting a block), reallocated sectors, CRC errors, command timeouts, errors in the SMART error log, failed self-test, no self-test within the last 8 days of power-on time, attribute below threshold in the past, NVMe wear ≥ 80 %, temperature ≥ 50 °C (SSDs: 65 °C) |

### Regular self-tests

SMART self-tests find bad sectors before data is read from them. Let smartd schedule them, for example a short test every day at 02:00 and a long test on the third Saturday of every month at 03:00, by adding `-s` to the `DEVICESCAN` line in `/etc/smartd.conf`:

```
DEVICESCAN -d removable -n standby -s (S/../.././02|L/../(1[5-9]|2[01])/6/03) -m root -M exec /usr/share/smartmontools/smartd-runner
```

Then run `systemctl restart smartd`; `smartd -q showtests` lists the next tests. Without scheduled tests the disks report *self-test overdue* as a warning.

**Btrfs storage and failing disks**

- One device per Btrfs filesystem with free space, data, raw size, usage, number of disks, the worst health of its disks, a problem sensor listing its critical and warning disks, the running operation (balance or scrub with progress, or the disk being removed). The usage sensor carries the profiles per data, metadata and system and the allocation per disk.
- Every report checks for each disk whether the data of its filesystem would still fit on the other disks (respecting the RAID profiles and a safety margin). The result is shown as *Removable* on the disk.
- Btrfs device errors count until a scrub that started after them finishes without uncorrectable errors. Failed reads, writes or flushes on a disk whose SMART data shows no media problem are reported as *connection errors* (cable, controller, or another disk stalling the controller), a warning; corrupted data, or failed requests together with media problems, make the disk critical.
- A critical disk raises a repair issue under **Settings → System → Repairs**:
  - **Removable**: confirm the repair to remove the disk from the filesystem. The host moves its data to the other disks with `btrfs device remove` and reports the progress. The host checks again before it starts and refuses while a balance runs or if the space no longer suffices.
  - **Not enough space**: the issue tells you how much space is missing and the minimum size of a new disk to buy.
  - **Balance running**: removal becomes possible once the balance has finished.
- A filesystem with less than 10 % free space raises a warning.
- Home Assistant never connects to the host for this. The removal request is handed to the host with the response to its next report (within 5 minutes).

**Logbook**

Every health change of a disk, a Btrfs filesystem or the host and every start and end of a balance or disk removal is written to the logbook with its reason, for example *Btrfs storage: health critical: critical: sde · warning: sdd* or *balance running (86 % done)*. The changed states are linked to that entry, so *What happened* in the activity details shows the reason. After a restart the current problems are written again.

**Host health**

- *Host problem* on the Proxmox node lists everything that needs attention on the host itself, each also as a repair issue:
  - failed systemd services,
  - no backup job, no backup yet, last backup failed or older than 8 days (backups made before container updates do not count),
  - Btrfs scrub never run, older than 35 days, or with errors it could not repair (errors it repaired are announced once by `scrub_finished`, not kept as a problem),
  - temperatures above the sensor's limit (or 85 °C / 95 °C); a warning needs two consecutive reports, a critical temperature is reported at once,
  - LVM thin pools above 80 % / 90 % (data or metadata),
  - new network interface errors within the last 24 hours, an expiring or expired web interface certificate, an unsynchronized clock and failed automatic updates.
- Sensors for failed services, last backup, temperatures and fans of the host (CPU, mainboard, GPU), LVM thin pools, link speed of the network interfaces, certificate expiry and the last run of unattended-upgrades; last scrub per Btrfs filesystem; kernel I/O errors of the last 24 hours per disk.

**Notifications**

Disk failures, low space, removals, host problems and finished scrubs fire the event `proxmox_host_monitor_alert`, so you can send push notifications, see [Notifications](#notifications). A scrub is announced by the next report after it ended (within 15 minutes); add `ExecStopPost=/usr/bin/systemctl start --no-block proxmox-host-monitor-disks.service` to your scrub service to report it right away.

**Setup from Home Assistant**

- The host scripts are installed from the setup dialog, either automatically over SSH or with a one-line command.
- Existing installations and similar services are detected first, and nothing is replaced without your confirmation.

## Installation

1. In HACS, add `https://github.com/Styx85/proxmox-host-monitor` as a custom repository of type **Integration** and install **Proxmox Host Monitor**.
2. Restart Home Assistant.
3. Add **Proxmox Host Monitor** under **Settings → Devices & services**.
4. Select the Proxmox VE node reboot button.
5. Choose how to install the host scripts:
   - **Install automatically over SSH**: enter host, user (`root`) and password. The password is used only for this connection and is **not stored**. The SSH host key is remembered and checked before the password is sent, so later updates only connect to the same host. The host has to accept a login with a password over SSH; keys and a second factor (2FA) are not supported. Otherwise use the command.
   - **Show a command**: run the displayed `curl … | bash` command as root in the Proxmox shell, for example **Datacenter → node → Shell** in the Proxmox web interface.

Both ways can be repeated later from the integration's options, for example after an update of the integration.

### Proxmox VE permissions

The Proxmox VE integration only creates node reboot buttons if its Proxmox user or API token has the `Sys.PowerMgmt` privilege on the node. Example for a dedicated user `ha-monitor@pve`:

```bash
pveum role add HAMonitor -privs "Sys.Audit,VM.Audit,Datastore.Audit,Sys.PowerMgmt,VM.PowerMgmt,VM.Snapshot"
pveum acl modify / -user ha-monitor@pve -role HAMonitor
```

An ACL on a deeper path such as `/nodes/<node>` replaces the privileges inherited from `/` for the same user. If you add a node-specific role there (for example `Sys.Modify` for the Proxmox VE package update entity), assign `HAMonitor` on that path as well.

## Notifications

The integration fires `proxmox_host_monitor_alert` once per situation:

| `type` | Data |
|---|---|
| `disk_too_hot` | `disk`, `model`, `serial`, `temperature`, `problems`, `pool`; sent instead of `disk_failing` when heat is the only critical problem |
| `disk_failing` | `disk`, `model`, `serial`, `problems`, `pool`, `removable`, `balance_running`, `missing_gb`, `needed_gb`, `recommended_gb` |
| `disk_missing` | `disk`, `model`, `serial`, `problems` (last known), `pool` |
| `guest_reports_missing` | – |
| `pool_space_low` | `pool`, `free_gb`, `percentage` |
| `removal_requested`, `removal_started`, `removal_finished` | `disk`, `serial`, `pool` |
| `removal_failed` | `disk`, `serial`, `reason` |
| `host_problem` | `code`, `item`, `value`, `severity` |
| `guest_update_finished`, `guest_update_failed` | `guest`, `vmid`, `version_from`, `version_to`, `snapshot`, `error` |
| `guest_rollback_requested`, `guest_rollback_finished`, `guest_rollback_failed` | `guest`, `vmid`, `snapshot`, `error` |
| `scrub_finished` | `pool`, `result` (`ok`, `repaired`, `uncorrectable`, `aborted`), `status`, `duration`, `errors`, `corrected`, `uncorrectable` |

Example automation for a push notification:

```yaml
triggers:
  - trigger: event
    event_type: proxmox_host_monitor_alert
actions:
  - action: notify.mobile_app_my_phone
    data:
      title: "Proxmox: {{ trigger.event.data.type | replace('_', ' ') }}"
      message: >
        {% set d = trigger.event.data %}
        {% if d.type == 'disk_failing' %}
          {{ d.disk }} ({{ d.model }}) is failing: {{ d.problems | join(', ') }}.
          {% if d.removable %}It can be removed from {{ d.pool }} under Settings → Repairs.
          {% elif d.missing_gb %}Buy a new disk of {{ d.recommended_gb }} GB (at least {{ d.needed_gb }} GB).{% endif %}
        {% elif d.type == 'disk_too_hot' %}
          {{ d.disk }} ({{ d.model }}) has {{ d.temperature }} °C. Check fans and airflow.
        {% elif d.type == 'pool_space_low' %}
          Only {{ d.free_gb }} GB ({{ d.percentage }} %) free on {{ d.pool }}.
        {% else %}
          {{ d.disk }} {{ d.pool or '' }} {{ d.reason or '' }}
        {% endif %}
      data:
        priority: high
        ttl: 0
```

### Fans and board temperatures

Fans and mainboard temperatures come from the Super I/O chip, which needs a kernel driver. Run `sensors-detect` from `lm-sensors` to find the chip; load the suggested driver (for example `nct6775` or `it87`) and add it to `/etc/modules-load.d/`. Some chips, such as the ITE IT8655E on many AMD mainboards, have no driver in the Linux kernel; the community driver [frankcrawford/it87](https://github.com/frankcrawford/it87) supports them via DKMS. Fans appear in Home Assistant once they have turned; temperature limits below 40 °C reported by the chip are ignored.

## What is installed on the host

| Path | Purpose |
|---|---|
| `/usr/local/sbin/proxmox-host-monitor-reboot` | reports the reboot status |
| `/usr/local/sbin/proxmox-host-monitor-disks` | reports SMART and Btrfs disk health and filesystems, runs confirmed disk removals (`--dry-run` prints the report) |
| `/usr/local/sbin/proxmox-host-monitor-guests` | reports container updates, runs confirmed updates and rollbacks (`--dry-run` prints the report) |
| `/etc/systemd/system/proxmox-host-monitor-{reboot,disks,guests}.{service,timer}` | every 5 minutes, 15 minutes and 6 hours |
| `/etc/smartmontools/run.d/60proxmox-host-monitor` | immediate report on smartd warnings |
| `/etc/proxmox-host-monitor/` | webhook URL and installed version |

`smartmontools` is installed if missing. Disk removals run as transient units `proxmox-host-monitor-remove-<serial>`, container updates and rollbacks as `proxmox-host-monitor-guest-<vmid>` with their log in `/var/log/proxmox-host-monitor/guest-<vmid>.log`. GitHub allows 60 unauthenticated API requests per hour; with many apps put a token into `/etc/proxmox-host-monitor/github-token`.

### Existing installations

Before changing anything, the installer looks for:

| Found | Action after confirming |
|---|---|
| an earlier Proxmox Host Monitor | **update** |
| the Proxmox Reboot Update status script and timer | **remove** |
| on the first installation: other smartd hooks posting to a Home Assistant webhook | **disable** (made non-executable, file kept) |
| other systemd services whose script posts to a Home Assistant webhook or calls `smartctl`, other smartd hooks, cron jobs posting to a Home Assistant webhook | **keep** (only listed) |

The installer never stops or disables other services: a script that posts to Home Assistant or calls `smartctl` may do something else entirely, such as reporting backups. Updating an existing Proxmox Host Monitor only replaces its own files (and removes Proxmox Reboot Update if it is still there).

Over SSH, Home Assistant shows the list and waits for confirmation. The one-line command updates its own files without asking and asks `Remove/disable the entries above and install? [y/N]` in the terminal only if something else would be removed or disabled. `--check` only lists, `--yes` skips the question.

### Uninstall

```bash
systemctl disable --now proxmox-host-monitor-{reboot,disks,guests}.timer
rm -rf /usr/local/sbin/proxmox-host-monitor-* /etc/systemd/system/proxmox-host-monitor-* \
       /etc/smartmontools/run.d/60proxmox-host-monitor /etc/proxmox-host-monitor \
       /var/lib/proxmox-host-monitor /var/log/proxmox-host-monitor
systemctl daemon-reload
```

## Migrating from Proxmox Reboot Update

1. Install Proxmox Host Monitor and add it as described above. Keep Proxmox Reboot Update installed for now.
2. The setup detects Proxmox Reboot Update and takes over its reboot button, its webhook and its update entity, including entity ID and history. Proxmox Reboot Update's configuration is removed afterwards.
3. Install the host scripts. The installer replaces the old `report-reboot-status-to-ha` script and timer after you confirm.
4. Uninstall Proxmox Reboot Update in HACS.

## Webhook payload

Custom scripts can report to the same webhook (`POST`, JSON, local network only). All keys are optional, but `required`, `disks` or `guests` is required:

```json
{
  "required": false,
  "disks": [
    {
      "name": "sda",
      "serial": "TESTHDD1",
      "model": "ST4000VX016",
      "status": "ok",
      "temperature": 37,
      "pending_sectors": 0,
      "problems": [{"code": "pending_sectors", "severity": "warning", "value": 3}]
    }
  ]
}
```

`status` is `ok`, `warning` or `critical`. `pools` describes Btrfs filesystems, see `report-disk-health` for the format. The response to a disk report can contain `commands` for the host; they are repeated until a report confirms them in `command_results`. Each disk report replaces the previous one; disks missing from it become unavailable. With `standby`, a list of the serial numbers of sleeping disks, these keep their last values, and every other disk missing from the report counts as failed. Without a report for 15 minutes (reboot) or 45 minutes (disks) the entities become unavailable. `guests` lists containers, see `report-guest-updates` for the format; its response can contain `guest_commands`, and the containers become unavailable after 13 hours without a report.

## Translations

English (`en.json`) is the reference translation. German is maintained with the integration, and additional community translations are welcome.

To add a translation:

1. Copy `custom_components/proxmox_host_monitor/translations/en.json`.
2. Rename the copy using the appropriate Home Assistant language code, for example `fr.json`, `nl.json`, or `es.json`.
3. Translate text values only. Do not change JSON keys.
4. Preserve placeholders such as `{command}` exactly.
5. Run:

   ```bash
   python3 scripts/check_translations.py
   ```

6. Submit a pull request.

Pull requests are automatically checked for:

- valid JSON
- missing translation keys
- additional or invalid translation keys
- empty values
- placeholder mismatches

Home Assistant's central translation platform is not available for custom integrations, so community translations are maintained directly in this repository.

## Development

This project was created with the help of ChatGPT by OpenAI and Claude by Anthropic, including assistance with architecture, implementation, documentation, and debugging.

Final testing, review, and publication were performed by the repository maintainer.

## License

MIT

# FP2 push diagnostics — packaged beta

Back up Home Assistant and your bridge settings first. Do not change the
FP2 firmware, zones or enabled entities during the baseline.

1. In the Home Assistant app store add the repository
   `https://github.com/Darkdragon14/aqara-rocketmq-bridge#beta/push-diagnostics`.
   Select **Aqara RocketMQ Bridge Beta** and check for **1.2.0-beta.6**.
   Install it and copy the stable settings privately. Do not start it yet.
2. Disable the stable bridge's watchdog and auto-start, stop the stable
   bridge, then start the beta. Both use port 8080. Never run both consumers.
   If using an internal add-on hostname, change the integration's bridge URL
   to the new reachable address. Keep the same token.
3. In HACS select Aqara Devices, choose Redownload, show beta versions,
   select **v1.6.1-beta.1**, and restart Home Assistant. Check presence and
   both detection areas. If updates fail, roll back.
4. Follow [Measurement](#measurement) below once pushes resume. To roll back,
   stop the beta and disable its auto-start and watchdog, restore the original
   bridge and its settings, URL and startup options, redownload your previous
   stable integration in HACS and restart Home Assistant.

## Alternative: building from source

Skip this section if you installed the packages above. This is a manual
test of two specific commits, not an automatic HACS or
add-on update. Use the two commit archives linked in issue #109. The version
labels may still show the stable versions. Keep a Home Assistant backup and
your existing bridge settings privately. If you cannot restore them, wait
for a packaged release. Keep the FP2 firmware, zones and entities unchanged.

### Bridge: choose one method

Extract the **bridge** archive. Do not run two consumers together.

- **Docker:** from the extracted root, build with
  `docker build -f docker/Dockerfile -t aqara-bridge:diagnostics-109 .`.
  Stop the original service and replace its image with the local image
  `aqara-bridge:diagnostics-109` using the same environment, network and
  ports. Keep the original image reference for rollback.
- **Home Assistant local add-on (advanced):** create a new folder
  `/addons/aqara_diagnostics_109` on the host. Copy the extracted `service/`
  directory into it and copy `addon/aqara-rocketmq-bridge/run.sh` keeping
  that relative path inside the new folder. Also copy `Dockerfile`, `config.yaml`
  and `build.yaml` from `addon/aqara-rocketmq-bridge/` directly into that
  new folder. In the **top-level copy** of `config.yaml`, remove the `image:`
  line so the build uses the local sources, set `slug: aqara_diagnostics_109`
  and `name: Aqara Bridge Diagnostics 109`. Refresh the add-on store, install
  the local add-on and copy the settings privately. The local Java build
  needs internet access, disk and RAM. Disable auto-start and watchdog on
  the stable add-on, stop it, then start the test add-on. If using the
  original add-on hostname, update the integration's bridge URL to the new
  reachable address. Keep the same token and port.

### Integration from source

Replace only `/config/custom_components/ha_aqara_devices` with the directory
of the same name under `custom_components/` in the **integration** archive.
Restart Home Assistant. Check presence updates before continuing; roll back
if they fail. Start measuring only once Aqara is delivering pushes again.

## Measurement

At the start, download diagnostics from the integration entry and record
the time, `uptime_seconds`, `raw_messages` and the Aqara portal's message
push counter. **Repeat both readings together after 48 uninterrupted hours.**
A check at 24 hours is optional and does not replace the final readings.
Compare
**end minus start** for each counter, not their totals. For example, 500
to 2,500 locally and 12,000 to 14,000 in the portal both mean +2,000.
If the bridge restarts, uptime resets or either counter rolls over, discard
the interval and start a new 48-hour baseline. Use differences for per-resource
counts too. Allow for portal reporting delays. Share only the
reviewed summary (uptime, raw and repeated counts, busiest resource IDs,
event counts, unchanged counts and intervals). Do not post the full file,
credentials, screenshots containing identifiers or raw `/stats` data.

For source installations only: to roll back, stop the beta bridge, restore the previous image or start
the original add-on with its former startup and watchdog settings, restore
the original bridge URL and integration directory, then restart Home
Assistant and check presence again. Remove the local test add-on when done.

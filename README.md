# NetBox DNS Transfer

NetBox DNS Transfer pulls each configured NetBox DNS zone over TCP AXFR every hour. Release **0.2.1** targets NetBox 4.7, NetBox DNS 1.7.4 through 1.7.x, and Python 3.12 or later. Use the Python version supported by your NetBox installation.

## Deploy

- [NetBox Docker](#netbox-docker)
- [Debian virtual environment](#debian-virtual-environment)
- [First run and troubleshooting](#first-run-and-troubleshooting)

Back up the NetBox database and configuration before installing or upgrading. Configure the authoritative server to allow AXFR from the address it sees for the NetBox worker, including any container NAT. The worker and the manual command need outbound TCP access to the transfer port, normally 53. This release supports source-IP-authorized TCP AXFR. TSIG is unsupported.

### Shared configuration

Add `netbox_dns` and `netbox_dns_transfer` to the active plugin list in that order. Merge these settings with any existing plugin configuration. Start with the hourly job disabled while validating the installation.

```python
PLUGINS = ["netbox_dns", "netbox_dns_transfer"]  # Keep other installed plugins.
PLUGINS_CONFIG = {}  # Keep existing entries when merging into a live configuration.
PLUGINS_CONFIG.setdefault("netbox_dns", {})["dnssync_disabled"] = True
PLUGINS_CONFIG["netbox_dns_transfer"] = {
    "enabled": False,
    "prune_ipam": True,
    "timeout": 15,
    "servers": {},
}
```

Set `dnssync_disabled` to prevent NetBox DNS's built-in IPAM DNSsync from writing records back during the transfer. The default AXFR source is the zone's SOA MName. To override it, use the numeric NetBox DNS zone ID as a string key. For zone 42, set `"servers": {"42": {"host": "192.0.2.53", "port": 53}}`. Set `prune_ipam` to `False` to pause tagged IPAM deletions while continuing DNS reconciliation and IPAM updates.

Set `vrf_id` in a zone's entry under `servers` to select the IPAM routing table. Get the numeric VRF ID from its NetBox detail URL and the zone ID from its NetBox DNS detail URL. Merge the settings below into your existing configuration.

```python
# Zone 42 writes to VRF 7 and keeps its default AXFR source.
PLUGINS_CONFIG["netbox_dns_transfer"]["servers"]["42"] = {"vrf_id": 7}
```

If a zone already has a `host` or `port` override, add `vrf_id` to that same dictionary. Once any zone specifies `vrf_id`, a zone without a VRF assignment uses Global and address matching is scoped to the destination routing table. An explicit `None` selects Global. Restart the worker and run a dry run after changing the mapping. Handle any existing Global entries separately. Prefix lookup uses the destination routing table.

### NetBox Docker

1. Copy this release's source tree into `plugins/netbox-dns-transfer` under your NetBox Docker Compose directory.
2. Apply the [shared configuration](#shared-configuration) in `configuration/plugins.py` or the equivalent configuration mounted into your containers.
3. Merge the following into `docker-compose.override.yml`. Substitute the exact NetBox 4.7-compatible base image your stack already uses. A custom base image retains its installed plugins. If your override already builds a custom image, build that base first under its own tag. Use the transfer image for both the app and worker.

```yaml
services:
  netbox:
    image: local/netbox-dns-transfer:0.2.1
    pull_policy: never
    build:
      context: ./plugins/netbox-dns-transfer
      dockerfile: Dockerfile
      args:
        NETBOX_IMAGE: docker.io/netboxcommunity/netbox:v4.7-5.1.2
  netbox-worker:
    image: local/netbox-dns-transfer:0.2.1
    pull_policy: never
```

Replace any previous `build` block for `netbox-worker` so the app and worker share the image built by the `netbox` service. Keep existing ports, mounts, and environment settings. With PostgreSQL and Redis running, build the image, stop the worker during the upgrade, and apply any outstanding dependency migrations.

```sh
docker compose config --quiet
docker compose build netbox
docker compose stop netbox-worker
docker compose run --rm --no-deps -T \
  --entrypoint /opt/netbox/venv/bin/python netbox /opt/netbox/netbox/manage.py migrate
docker compose up -d --wait netbox netbox-worker
docker compose exec netbox /opt/netbox/venv/bin/python /opt/netbox/netbox/manage.py check
docker compose exec netbox-worker /opt/netbox/venv/bin/python \
  /opt/netbox/netbox/manage.py sync_dns_zones --dry-run
```

Running the dry run in the worker container tests DNS and AXFR from that container's network. After reviewing the results, set `enabled` to `True` and run `docker compose restart netbox netbox-worker`. [NetBox Docker plugin guide](https://github.com/netbox-community/netbox-docker/wiki/Using-Netbox-Plugins)

### Debian virtual environment

These steps use an archive or Git installation under `/opt/netbox` with the default systemd services. Adjust paths or service names to match your installation. Copy the release source to a stable directory outside the NetBox checkout, such as `/opt/netbox-plugins/netbox-dns-transfer-0.2.1`, so it remains available during NetBox upgrades.

1. Add `/opt/netbox-plugins/netbox-dns-transfer-0.2.1` on its own line in `/opt/netbox/local_requirements.txt`. Keep the other requirements.
2. Apply the [shared configuration](#shared-configuration) in `/opt/netbox/netbox/netbox/configuration.py`. If your services use a different configuration module, update that file.
3. Install into the NetBox virtual environment, apply migrations, and start both services. Run management commands as the configured NetBox service account and with its environment if your services use an environment file.

```sh
sudo systemctl stop netbox-rq netbox
sudo /opt/netbox/venv/bin/python -m pip install -r /opt/netbox/local_requirements.txt
sudo -u netbox /opt/netbox/venv/bin/python /opt/netbox/netbox/manage.py migrate
sudo /opt/netbox/venv/bin/python /opt/netbox/netbox/manage.py collectstatic --no-input
sudo -u netbox /opt/netbox/venv/bin/python /opt/netbox/netbox/manage.py check
sudo systemctl start netbox netbox-rq
sudo -u netbox /opt/netbox/venv/bin/python /opt/netbox/netbox/manage.py sync_dns_zones --dry-run
```

After reviewing the dry run, set `enabled` to `True` and run `sudo systemctl restart netbox netbox-rq`. The requirements entry lets NetBox's `upgrade.sh` reinstall the plugin into a replacement virtual environment. Update the path when switching releases. [NetBox plugin installation](https://github.com/netbox-community/netbox/blob/main/docs/plugins/installation.md)

### First run and troubleshooting

- Define the zones and SOA nameservers in NetBox DNS before running the transfer. The job processes all configured zones.
- `sync_dns_zones --dry-run` attempts transfers, validates proposed changes, and rolls back database writes. The manual command runs even with the hourly job disabled. To run immediately after reviewing the preview, rerun the same command without `--dry-run`.
- Look for **DNS Zone Transfer** in NetBox's jobs list and verify its 60-minute interval. The job logs each IPAM addition or removal with its CIDR and DNS name, followed by totals. The manual command prints equivalent output.
- For connection failures or refusals, check hostname resolution, the nameserver's transfer ACL, and the worker's TCP path. A failed zone transfer leaves that zone untouched and skips IPAM deletion for the run.
- For an application rollback, set `enabled` to `False` and restart both services. If reverting the package, restore the previous Docker image or virtual-environment requirement. Reverting the package leaves synchronized data in the database. Recover data separately from the pre-deployment backup if required.

The transfer plugin adds no schema migrations or static files. The deployment commands cover migrations and static collection for NetBox and its installed dependencies where applicable. Run `manage.py test netbox_dns_transfer.tests` from an isolated NetBox test installation to verify a release.

## Reconciliation

- Imports A and CNAME records and their TTLs. Removes stale records with a standard DNS wire format, preserving NS, SOA, plugin-managed records, and A, AAAA, or CNAME records for nameservers. Record changes for each zone are atomic.
- Resolves aliases through transferred zones in the same view, then uses the system resolver for targets outside those zones. A dangling or cyclic alias is imported and logged. For shared addresses, IPAM's single DNS name prefers a direct A owner, then uses alphabetical order. With no VRF options, existing rows are matched by host address across VRFs for compatibility.
- Sets the mask on new and matched IPAM addresses to the length of the most specific containing prefix in that address's routing table. If no usable prefix exists, the address receives a /32 for IPv4 or a /128 for IPv6. A /0 prefix is excluded because NetBox requires a nonzero mask on an IP address.
- Tags newly created IPAM addresses **DNS Transfer Created** (`dns-transfer-created`). Existing addresses keep their tags when their DNS name is updated.
- After a complete run, deletes tagged IPAM addresses with no assignment or description whose DNS name is blank or missing from the transferred zone owners. Configured nameserver names are retained. Device and VM assignments both protect an address. An empty zone inventory, failed transfer, or failed zone reconciliation skips deletion.

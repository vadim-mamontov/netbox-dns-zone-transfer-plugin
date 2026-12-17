from collections import defaultdict
from contextlib import contextmanager
from ipaddress import ip_address

import dns.exception
import dns.name
import dns.rdata
import dns.rdataclass
import dns.rdatatype
from django.db import connection, transaction
from django.db.models import Func, IntegerField
from extras.models import Tag
from ipam.models import IPAddress, Prefix, VRF
from netbox.plugins.utils import get_plugin_config
from netbox_dns.choices import RecordStatusChoices
from netbox_dns.models import Record, Zone

from .transfer import AddressLookup, address_names, fqdn, records_from, transfer_zone

PLUGIN = "netbox_dns_transfer"
IPAM_TAG_SLUG = "dns-transfer-created"


@contextmanager
def synchronization_lock():
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_lock(hashtextextended(%s, 0))", [PLUGIN])
        acquired, = cursor.fetchone()
    try:
        yield acquired
    finally:
        if acquired:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_unlock(hashtextextended(%s, 0))", [PLUGIN])


def record_owner(record, origin):
    return dns.name.from_text(record.name, origin=origin).canonicalize()


def sync_records(zone, snapshot, incoming, nameservers):
    origin = snapshot.origin
    desired = {(item.name, item.type, item.value): item for item in incoming}
    existing = {}
    removed = 0
    for record in zone.records.select_for_update().order_by("pk"):
        if record.managed or record.type in ("NS", "SOA"):
            continue
        owner = record_owner(record, origin)
        protected = record.type in ("A", "AAAA", "CNAME") and (
            owner in nameservers or dns.name.from_text(record.name).canonicalize() in nameservers
        )
        try:
            rdtype = dns.rdatatype.from_text(record.type)
        except dns.rdatatype.UnknownRdatatype:
            # NetBox DNS also supports pseudo-records without a wire format.
            continue
        data = dns.rdata.from_text(
            dns.rdataclass.IN, rdtype, record.value, origin=origin, relativize=False
        )
        rrset = snapshot.get_rdataset(owner, rdtype)
        if record.type in ("A", "CNAME"):
            value = data.address if record.type == "A" else fqdn(data.target)
            key = (owner.relativize(origin).to_text(), record.type, value)
            if key in desired and key not in existing:
                existing[key] = record
                continue
            found = False
        else:
            found = rrset is not None and data in rrset
        if not found and not protected:
            record.delete()
            removed += 1

    updated = 0
    for key, record in existing.items():
        item = desired[key]
        if record.ttl != item.ttl or record.status != RecordStatusChoices.STATUS_ACTIVE:
            record.ttl = item.ttl
            record.status = RecordStatusChoices.STATUS_ACTIVE
            record.full_clean()
            record.save()
            updated += 1

    created = 0
    for key, item in desired.items():
        if key not in existing:
            record = Record(
                zone=zone, name=item.name, type=item.type, value=item.value,
                ttl=item.ttl, disable_ptr=item.type == "A",
            )
            record.full_clean()
            record.save()
            created += 1
    return created, updated, removed


def prefix_length_for(host, vrf_id):
    host_mask = ip_address(host).max_prefixlen
    prefix_length = (
        Prefix.objects.filter(vrf_id=vrf_id, prefix__net_contains_or_equals=f"{host}/{host_mask}")
        .annotate(mask=Func("prefix", function="MASKLEN", output_field=IntegerField()))
        .filter(mask__gt=0)
        .order_by("-mask")
        .values_list("mask", flat=True)
        .first()
    )
    return prefix_length if prefix_length is not None else host_mask


def sync_ipam(names_by_ip, live_names, prune, change_log, *, scope_to_vrf):
    added = changed = removed = 0
    tag = Tag.objects.filter(slug=IPAM_TAG_SLUG).first()
    for (host, vrf_id), choices in names_by_ip.items():
        preferred = min(choices)[1]
        matches = IPAddress.objects.select_for_update().filter(address__net_host=host)
        if scope_to_vrf:
            matches = matches.filter(vrf_id=vrf_id)
        addresses = list(matches)
        if not addresses:
            prefix_length = prefix_length_for(host, vrf_id)
            address = IPAddress(
                address=f"{host}/{prefix_length}", dns_name=preferred, vrf_id=vrf_id,
            )
            address.full_clean()
            address.save()
            if tag is None:
                tag, _ = Tag.objects.get_or_create(
                    slug=IPAM_TAG_SLUG, defaults={"name": "DNS Transfer Created"}
                )
            address.tags.add(tag)
            change_log.append(f"IPAM address added: {address.address} ({address.dns_name})")
            added += 1
        for address in addresses:
            prefix_length = prefix_length_for(host, address.vrf_id)
            if address.dns_name != preferred or address.address.prefixlen != prefix_length:
                address.address = f"{host}/{prefix_length}"
                address.dns_name = preferred
                address.full_clean()
                address.save(update_fields=("address", "dns_name", "last_updated"))
                changed += 1

    if prune and tag is not None:
        candidates = IPAddress.objects.select_for_update(of=("self",)).filter(
            tags=tag,
            assigned_object_type__isnull=True,
            assigned_object_id__isnull=True,
            description="",
        ).order_by("pk")
        for address in candidates.iterator(chunk_size=1000):
            if address.dns_name.rstrip(".").lower() not in live_names:
                dns_name = address.dns_name or "no DNS name"
                message = f"IPAM address removed: {address.address} ({dns_name})"
                address.delete()
                change_log.append(message)
                removed += 1
    return added, changed, removed


def zone_signature(zone):
    return zone.pk, zone.view_id, zone.name, zone.soa_mname_id


def synchronize(logger, dry_run=False):
    timeout = get_plugin_config(PLUGIN, "timeout")
    servers = get_plugin_config(PLUGIN, "servers")
    prune = get_plugin_config(PLUGIN, "prune_ipam")
    with synchronization_lock() as acquired:
        if not acquired:
            logger.warning("DNS transfer sync is already running")
            return 0

        zones = list(Zone.objects.select_related("soa_mname").prefetch_related("nameservers"))
        if not zones:
            logger.info("No zones configured. IPAM cleanup skipped.")
            return 0

        zone_options = {zone.pk: servers.get(str(zone.pk), {}) for zone in zones}
        scope_to_vrf = any("vrf_id" in options for options in zone_options.values())
        vrf_by_zone = {pk: options.get("vrf_id") for pk, options in zone_options.items()}
        vrf_ids = set()
        for pk, vrf_id in vrf_by_zone.items():
            if vrf_id is None:
                continue
            if type(vrf_id) is not int or vrf_id < 1:
                logger.error(f"Zone {pk} has an invalid vrf_id: {vrf_id!r}")
                return 1
            vrf_ids.add(vrf_id)
        if vrf_ids:
            missing = vrf_ids - set(VRF.objects.filter(pk__in=vrf_ids).values_list("pk", flat=True))
            if missing:
                logger.error(f"Configured VRF IDs do not exist: {', '.join(map(str, sorted(missing)))}")
                return 1

        snapshots = {}
        zone_origins = defaultdict(set)
        nameservers = set()
        failed = 0
        for zone in zones:
            origin = dns.name.from_text(fqdn(zone.name))
            zone_origins[zone.view_id].add(origin)
            override = zone_options[zone.pk]
            server = override.get("host", zone.soa_mname.name)
            port = override.get("port", 53)
            nameservers.update(
                dns.name.from_text(fqdn(name))
                for name in [zone.soa_mname.name, server, *(ns.name for ns in zone.nameservers.all())]
            )
            try:
                snapshot = transfer_zone(origin, server, port, timeout)
            except (dns.exception.DNSException, OSError, EOFError, ValueError) as exc:
                logger.error(f"AXFR failed for {zone.name} (zone {zone.pk}) via {server}: {exc}")
                failed += 1
                continue
            snapshots[zone.view_id, origin] = snapshot
            logger.info(f"Transferred {zone.name} (zone {zone.pk}) via {server}")
            nameservers.update(
                data.target.canonicalize()
                for _, _, data in snapshot.iterate_rdatas(dns.rdatatype.NS)
            )

        lookup = AddressLookup(snapshots, zone_origins, timeout)
        names_by_ip = defaultdict(set)
        live_names = {name.to_text(omit_final_dot=True) for name in nameservers}
        for zone in zones:
            origin = dns.name.from_text(fqdn(zone.name))
            snapshot = snapshots.get((zone.view_id, origin))
            if snapshot is None:
                continue
            incoming = list(records_from(snapshot))
            zone_addresses = address_names(incoming, lookup, zone.view_id, origin, logger.warning)
            try:
                with transaction.atomic():
                    current_zone = Zone.objects.select_for_update().get(pk=zone.pk)
                    if zone_signature(current_zone) != zone_signature(zone):
                        raise ValueError("Zone settings changed during AXFR")
                    added, changed, removed = sync_records(current_zone, snapshot, incoming, nameservers)
                    if dry_run:
                        transaction.set_rollback(True)
            except Exception:
                logger.exception(f"DNS record sync failed for {zone.name} (zone {zone.pk})")
                failed += 1
                continue
            for host, choices in zone_addresses.items():
                names_by_ip[host, vrf_by_zone[zone.pk]].update(choices)
            live_names.update(name.to_text(omit_final_dot=True).lower() for name in snapshot.nodes)
            logger.info(f"{zone.name}: {added} records added, {changed} updated, {removed} removed")

        change_log = []
        with transaction.atomic():
            current_signatures = {
                zone_signature(zone) for zone in Zone.objects.select_for_update().order_by("pk")
            }
            complete = not failed and current_signatures == {zone_signature(zone) for zone in zones}
            if prune and not complete:
                logger.warning("IPAM cleanup skipped because a zone failed or changed")
            added, changed, removed = sync_ipam(
                names_by_ip, live_names, prune and complete, change_log, scope_to_vrf=scope_to_vrf,
            )
            if dry_run:
                transaction.set_rollback(True)
        for message in change_log:
            logger.info(f"Dry run: {message}" if dry_run else message)
        logger.info(f"IPAM: {added} addresses added, {changed} updated, {removed} removed")
        return failed

import logging
import socketserver
import struct
import threading
from unittest.mock import patch

import dns.message
import dns.rrset
from django.test import TestCase
from extras.models import Tag
from ipam.models import IPAddress, Prefix, VRF
from netbox_dns.models import NameServer, Record, View, Zone

from .sync import IPAM_TAG_SLUG, synchronize


class AXFRHandler(socketserver.StreamRequestHandler):
    def handle(self):
        length, = struct.unpack("!H", self.rfile.read(2))
        query = dns.message.from_wire(self.rfile.read(length))
        reply = dns.message.make_response(query)
        zone = query.question[0].name.to_text()
        if self.server.refuse:
            reply.set_rcode(dns.rcode.REFUSED)
        else:
            soa = dns.rrset.from_text(zone, 300, "IN", "SOA", f"ns.{zone} hostmaster.{zone} 1 300 300 300 300")
            reply.answer.extend([
                soa,
                dns.rrset.from_text(zone, 300, "IN", "NS", f"ns.{zone}"),
                dns.rrset.from_text(f"www.{zone}", 120, "IN", "A", "192.0.2.20"),
                dns.rrset.from_text(f"new.{zone}", 120, "IN", "A", "192.0.2.21"),
                dns.rrset.from_text(f"alias.{zone}", 120, "IN", "CNAME", f"www.{zone}"),
                soa,
            ])
        wire = reply.to_wire()
        self.wfile.write(struct.pack("!H", len(wire)) + wire)


class TransferTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        nameserver = NameServer.objects.create(name="ns.transfer.test")
        view = View.objects.first() or View.objects.create(name="default")
        cls.zone = Zone.objects.create(
            view=view, name="transfer.test", soa_mname=nameserver,
            soa_rname="hostmaster.transfer.test", default_ttl=300, soa_ttl=300,
            soa_refresh=300, soa_retry=300, soa_expire=300, soa_minimum=300,
        )
        cls.zone.nameservers.add(nameserver)
        Record.objects.create(zone=cls.zone, name="ns", type="A", value="192.0.2.53", disable_ptr=True)
        Record.objects.create(zone=cls.zone, name="old", type="A", value="192.0.2.30", disable_ptr=True)
        cls.stale = IPAddress.objects.create(address="192.0.2.30/24", dns_name="old.transfer.test")
        cls.example = IPAddress.objects.create(address="192.0.2.20/24")
        cls.described = IPAddress.objects.create(address="192.0.2.31/24", description="Reserved")
        cls.empty = IPAddress.objects.create(address="192.0.2.32/24")
        cls.untagged = IPAddress.objects.create(address="192.0.2.33/24", dns_name="stale.transfer.test")
        tag = Tag.objects.create(name="DNS Transfer Created", slug=IPAM_TAG_SLUG)
        for address in (cls.stale, cls.described, cls.empty):
            address.tags.add(tag)

    def setUp(self):
        server = socketserver.TCPServer(("127.0.0.1", 0), AXFRHandler)
        server.refuse = False
        self.server = server
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.transfer_settings = {
            "timeout": 2, "prune_ipam": True,
            "servers": {str(self.zone.pk): {"host": "127.0.0.1", "port": server.server_address[1]}},
        }
        patcher = patch(
            "netbox_dns_transfer.sync.get_plugin_config",
            side_effect=lambda _, key: self.transfer_settings[key],
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.logger = logging.getLogger(__name__)

    def test_axfr_reconciles_dns_and_ipam(self):
        with self.assertLogs(self.logger, "INFO") as logs:
            self.assertEqual(synchronize(self.logger), 0)
        address_changes = [
            record.getMessage() for record in logs.records
            if record.getMessage().startswith("IPAM address ")
        ]
        self.assertCountEqual(address_changes, [
            "IPAM address added: 192.0.2.21/32 (new.transfer.test)",
            "IPAM address removed: 192.0.2.30/24 (old.transfer.test)",
            "IPAM address removed: 192.0.2.32/24 (no DNS name)",
        ])
        records = self.zone.records
        self.assertTrue(records.filter(name="www", type="A", ttl=120).exists())
        self.assertTrue(records.filter(name="alias", type="CNAME", value="www.transfer.test.").exists())
        self.assertTrue(records.filter(name="ns", type="A").exists())
        self.assertFalse(records.filter(name="old").exists())
        self.example.refresh_from_db()
        self.assertEqual(str(self.example.address), "192.0.2.20/32")
        self.assertEqual(self.example.dns_name, "www.transfer.test")
        self.assertFalse(self.example.tags.exists())
        self.assertTrue(IPAddress.objects.filter(
            address="192.0.2.21/32", dns_name="new.transfer.test", tags__slug=IPAM_TAG_SLUG,
        ).exists())
        self.assertFalse(IPAddress.objects.filter(pk__in=[self.stale.pk, self.empty.pk]).exists())
        self.assertTrue(IPAddress.objects.filter(pk=self.described.pk).exists())
        self.assertTrue(IPAddress.objects.filter(pk=self.untagged.pk).exists())
        count = records.count()
        self.assertEqual(synchronize(self.logger), 0)
        self.assertEqual(records.count(), count)

    def test_refused_transfer_preserves_existing_rows(self):
        self.server.refuse = True
        with self.assertLogs(self.logger, "ERROR"):
            self.assertEqual(synchronize(self.logger), 1)
        self.assertTrue(self.zone.records.filter(name="old").exists())
        self.assertTrue(IPAddress.objects.filter(pk=self.stale.pk).exists())

    def test_zone_uses_configured_vrf(self):
        vrf = VRF.objects.create(name="Customer")
        Prefix.objects.create(prefix="192.0.2.0/24", vrf=vrf)
        Prefix.objects.create(prefix="192.0.2.16/28", vrf=vrf)
        Prefix.objects.create(prefix="192.0.2.20/32")
        existing = IPAddress.objects.create(
            address="192.0.2.21/32", dns_name="new.transfer.test", vrf=vrf,
        )
        self.transfer_settings["servers"][str(self.zone.pk)]["vrf_id"] = vrf.pk
        self.assertEqual(synchronize(self.logger), 0)
        self.example.refresh_from_db()
        self.assertEqual(self.example.dns_name, "")
        self.assertTrue(IPAddress.objects.filter(
            address="192.0.2.20/28", dns_name="www.transfer.test", vrf=vrf,
            tags__slug=IPAM_TAG_SLUG,
        ).exists())
        existing.refresh_from_db()
        self.assertEqual(str(existing.address), "192.0.2.21/28")

    def test_dry_run_rolls_back_changes(self):
        self.assertEqual(synchronize(self.logger, dry_run=True), 0)
        self.assertFalse(self.zone.records.filter(name="www").exists())
        self.assertTrue(IPAddress.objects.filter(pk=self.stale.pk).exists())
        self.example.refresh_from_db()
        self.assertEqual(self.example.dns_name, "")

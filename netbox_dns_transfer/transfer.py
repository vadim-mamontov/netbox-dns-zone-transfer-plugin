from collections import defaultdict
from dataclasses import dataclass
from ipaddress import ip_address

import dns.exception
import dns.name
import dns.query
import dns.rdatatype
import dns.resolver
import dns.xfr
import dns.zone


def fqdn(value):
    return dns.name.from_text(str(value)).canonicalize().to_text()


@dataclass(frozen=True)
class RecordData:
    name: str
    type: str
    value: str
    ttl: int


def transfer_zone(origin, server, port, timeout):
    try:
        endpoints = [str(ip_address(server))]
    except ValueError:
        endpoints = [
            str(address)
            for address in dns.resolver.resolve_name(
                fqdn(server), lifetime=timeout
            ).addresses()
        ]

    for endpoint in endpoints:
        snapshot = dns.zone.Zone(origin, relativize=False)
        query, _ = dns.xfr.make_query(snapshot, serial=None)
        try:
            dns.query.inbound_xfr(
                endpoint, snapshot, query=query, port=port,
                timeout=timeout, lifetime=timeout,
            )
            snapshot.check_origin()
            return snapshot
        except (dns.exception.DNSException, OSError, EOFError) as exc:
            last_error = exc
    if not endpoints:
        raise ValueError(f"{server} has no usable address")
    raise last_error


def records_from(snapshot):
    for name, ttl, data in snapshot.iterate_rdatas():
        if data.rdtype == dns.rdatatype.A:
            value = data.address
        elif data.rdtype == dns.rdatatype.CNAME:
            value = fqdn(data.target)
        else:
            continue
        yield RecordData(
            name.canonicalize().relativize(snapshot.origin).to_text(),
            dns.rdatatype.to_text(data.rdtype), value, ttl,
        )


class AddressLookup:
    def __init__(self, snapshots, zone_origins, timeout):
        self.snapshots = snapshots
        self.zone_origins = zone_origins
        self.timeout = timeout
        self.external = {}

    def resolve(self, view_id, target):
        name = dns.name.from_text(target)
        visited = set()
        while name not in visited:
            visited.add(name)
            origins = [
                origin for origin in self.zone_origins[view_id]
                if name.is_subdomain(origin)
            ]
            if not origins:
                if name not in self.external:
                    try:
                        answer = dns.resolver.resolve_name(name, lifetime=self.timeout)
                        self.external[name] = tuple(answer.addresses())
                    except dns.exception.DNSException:
                        self.external[name] = ()
                return self.external[name]
            snapshot = self.snapshots.get((view_id, max(origins, key=len)))
            if snapshot is None:
                return ()
            addresses = [
                data.address
                for rdtype in (dns.rdatatype.A, dns.rdatatype.AAAA)
                for data in (snapshot.get_rdataset(name, rdtype) or ())
            ]
            if addresses:
                return addresses
            aliases = snapshot.get_rdataset(name, dns.rdatatype.CNAME)
            if not aliases:
                return ()
            name = aliases[0].target.canonicalize()
        return ()


def address_names(records, lookup, view_id, origin, warn):
    names = defaultdict(set)
    for record in records:
        owner = dns.name.from_text(record.name, origin=origin).to_text(
            omit_final_dot=True
        )
        if record.type == "A":
            addresses = (record.value,)
            priority = 0
        else:
            addresses = lookup.resolve(view_id, record.value)
            priority = 1
            if not addresses:
                warn(f"{owner} has no resolvable IP address (target {record.value})")
        for address in addresses:
            names[address].add((priority, owner))
    return names

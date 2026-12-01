from netbox.plugins import PluginConfig


class DNSTransferConfig(PluginConfig):
    name = "netbox_dns_transfer"
    verbose_name = "NetBox DNS Transfer"
    description = "Synchronize authoritative DNS zones and IPAM"
    version = "0.2.0"
    min_version = "4.7.0"
    default_settings = {
        "enabled": True,
        "prune_ipam": True,
        "servers": {},
        "timeout": 15,
    }

    def ready(self):
        super().ready()
        from . import jobs  # noqa: F401


config = DNSTransferConfig

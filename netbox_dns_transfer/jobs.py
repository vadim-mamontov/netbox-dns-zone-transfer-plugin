from core.exceptions import JobFailed
from netbox.jobs import JobRunner, system_job
from netbox.plugins.utils import get_plugin_config

from .sync import PLUGIN, synchronize


@system_job(interval=60)
class DNSZoneTransferJob(JobRunner):
    class Meta:
        name = "DNS Zone Transfer"

    def run(self, *args, **kwargs):
        if not get_plugin_config(PLUGIN, "enabled"):
            self.logger.info("Scheduled DNS transfer is disabled")
            return
        if synchronize(self.logger):
            raise JobFailed("One or more DNS zones failed to synchronize")

ARG NETBOX_IMAGE=docker.io/netboxcommunity/netbox:v4.7-5.1.2
FROM ${NETBOX_IMAGE}

USER root
COPY pyproject.toml README.md /tmp/netbox-dns-transfer/
COPY netbox_dns_transfer /tmp/netbox-dns-transfer/netbox_dns_transfer
RUN /usr/local/bin/uv pip install --python /opt/netbox/venv/bin/python /tmp/netbox-dns-transfer \
    && rm -rf /tmp/netbox-dns-transfer
USER netbox:root

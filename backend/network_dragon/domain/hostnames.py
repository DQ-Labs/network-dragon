"""Which devices to look up, and how lookup answers become hostnames.

Names are labels: they never create, merge or move a device, and silence never
clears one. The primary hostname is the best source that answered this time.
"""

from sqlalchemy import or_, select

from network_dragon.domain.ingest import emit
from network_dragon.persistence.models import Device, HostName

# DNS names come from DHCP or an administrator; mDNS and NetBIOS are self-reported.
PRECEDENCE = ("dns", "mdns", "netbios")


def due(session, config, network_id, now):
    """Online devices whose names were never looked up, or not for a while."""
    stale = now - config.hostname_refresh_seconds
    return [
        (device.id, device.ip)
        for device in session.scalars(
            select(Device)
            .where(
                Device.network_id == network_id,
                Device.canonical_id.is_(None),
                Device.archived.is_(False),
                Device.presence == "online",
                or_(Device.names_checked_at.is_(None), Device.names_checked_at < stale),
            )
            .order_by(Device.ip)
            .limit(config.max_targets)
        )
    ]


def apply(session, network, run, checked, results, at, config):
    """Record `results` ({ip: {source: name}}) for the (device id, ip) pairs looked up."""
    for device_id, ip in checked:
        device = session.get(Device, device_id)
        # An address that moved while we asked might belong to someone else now.
        if device is None or device.ip != ip or device.canonical_id:
            continue
        device.names_checked_at = at
        names = results.get(ip, {})
        for source, name in names.items():
            row = session.scalar(
                select(HostName).where(
                    HostName.device_id == device.id,
                    HostName.source == source,
                    HostName.name == name,
                )
            )
            if row:
                row.last_seen = at
            else:
                session.add(
                    HostName(
                        device_id=device.id, source=source, name=name, first_seen=at, last_seen=at
                    )
                )
        source = next((s for s in PRECEDENCE if s in names), None)
        if source and names[source] != device.hostname:
            emit(
                session,
                network,
                device,
                run,
                "identity.hostname",
                at,
                {"before": device.hostname, "after": names[source], "source": source},
                config,
                suffix="lookup",
                # The first name a device ever gets is an observation, not a change.
                baseline=not device.hostname,
            )
            device.hostname = names[source]

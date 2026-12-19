import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from sqlalchemy.orm import Session

from network_dragon.domain import hostnames
from network_dragon.domain.ingest import ingest, reset_misses
from network_dragon.notifications.pushover import Pushover
from network_dragon.persistence.db import transaction
from network_dragon.persistence.models import Job, Network, Profile, Run, uid
from network_dragon.scanner.names import lookup
from network_dragon.scanner.process import execute
from network_dragon.worker.dispatcher import dispatch_one, dispatch_test
from network_dragon.worker.queue import acquire, claim, fenced, schedule, seed_profiles

log = logging.getLogger(__name__)


def look_up(config, checked):
    return lookup(
        [ip for _, ip in checked],
        sources=config.hostname_sources,
        resolver=config.hostname_resolver,
    )


def run_worker(engine, config, once=False):
    owner, current, future = uid(), None, None
    # (future, network id, run id, [(device id, ip)]) for the lookup after a discovery.
    names = None
    cancel = threading.Event()
    provider = Pushover()
    maintenance_at = time.time() + 3600
    with transaction(engine) as session:
        seed_profiles(session, config)
    with ThreadPoolExecutor(max_workers=1) as executor:
        try:
            while True:
                now = time.time()
                with transaction(engine) as session:
                    generation = acquire(session, owner, now)
                    if generation is None:
                        cancel.set()
                        raise RuntimeError("Another worker holds the installation lease")
                    if current:
                        job = session.get(Job, current)
                        if job.generation != generation or job.cancel_requested:
                            cancel.set()
                        else:
                            job.lease_until = now + 20
                    try:
                        schedule(session, config, now)
                    except ValueError:
                        # Invalid live configuration is not permission to widen scope.
                        pass
                if future and future.done():
                    try:
                        data, args = future.result()
                        with transaction(engine) as session:
                            job = session.get(Job, current)
                            profile = session.get(Profile, job.profile_id)
                            if (
                                not fenced(session, owner, job.generation, time.time())
                                or job.cancel_requested
                            ):
                                raise ValueError("Obsolete or cancelled scan result")
                            run = ingest(
                                session,
                                network_id=job.network_id,
                                data=data,
                                kind=profile.kind,
                                config=config,
                                targets=job.target,
                                run_id=job.id,
                                source="live",
                                observed_at=job.started_at,
                                profile_revision=f"{profile.id}:{profile.revision}",
                                job_id=job.id,
                                arguments=args,
                            )
                            job.status, job.finished_at = (
                                run.status if run.status != "suspect" else "partial",
                                time.time(),
                            )
                            checked = (
                                hostnames.due(session, config, job.network_id, time.time())
                                if profile.kind == "discovery"
                                and config.hostname_lookup
                                and config.hostname_sources
                                and run.status in {"succeeded", "partial"}
                                else []
                            )
                            names_for = (job.network_id, run.id, checked)
                        if checked:
                            names = (executor.submit(look_up, config, checked), *names_for)
                    except Exception as exc:
                        with transaction(engine) as session:
                            job = session.get(Job, current)
                            if fenced(session, owner, job.generation, time.time()):
                                job.status = "cancelled" if job.cancel_requested else "failed"
                                job.error = (
                                    str(exc)[:300]
                                    if isinstance(exc, ValueError)
                                    else "Scan execution failed"
                                )
                                job.finished_at = time.time()
                                profile = session.get(Profile, job.profile_id)
                                if profile.kind == "discovery":
                                    reset_misses(session, job.network_id)
                                    # A deliberate cancel says nothing about the scanner's health.
                                    if not job.cancel_requested:
                                        network = session.get(Network, job.network_id)
                                        network.health = "unhealthy"
                                        network.health_reason = job.error
                    current, future = None, None
                if names and names[0].done():
                    apply_names(engine, config, owner, generation, names)
                    names = None
                dispatch_one(engine, config, provider, now)
                dispatch_test(engine, config, provider, now)
                if not future and not names:
                    with transaction(engine) as session:
                        current = claim(session, owner, generation, time.time())
                    if current:
                        with Session(engine) as session:
                            job = session.get(Job, current)
                            assert job is not None
                            network = session.get(Network, job.network_id)
                            profile = session.get(Profile, job.profile_id)
                            session.expunge(network)
                            session.expunge(profile)
                            target = job.target
                        cancel.clear()
                        future = executor.submit(
                            execute, config, network, profile, target, cancel.is_set
                        )
                if not future and not names and now >= maintenance_at:
                    from network_dragon.operations.backup import backup
                    from network_dragon.operations.retention import cleanup
                    from network_dragon.persistence.models import Setting

                    cleanup(engine, config, now)
                    with Session(engine) as session:
                        last = session.get(Setting, "last_backup")
                        needs_backup = not last or now - last.value["at"] > 86400
                    if needs_backup:
                        backup(config)
                    maintenance_at = now + 3600
                if once and not future and not names:
                    break
                time.sleep(1)
        finally:
            cancel.set()


def apply_names(engine, config, owner, generation, names):
    """Store a finished lookup; a failure here is logged and never touches the scan."""
    future, network_id, run_id, checked = names
    try:
        results = future.result()
        with transaction(engine) as session:
            if fenced(session, owner, generation, time.time()):
                hostnames.apply(
                    session,
                    session.get(Network, network_id),
                    session.get(Run, run_id),
                    checked,
                    results,
                    time.time(),
                    config,
                )
    except Exception:
        log.exception("Hostname lookup failed; scan results are unaffected")

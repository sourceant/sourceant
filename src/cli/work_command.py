"""The `sourceant work` command: one process doing background work.

One job at a time. More at once is more of these, not more threads, because a
worker has to be able to stop work that has gone on too long and a thread
cannot be stopped. Running several is a matter for whatever starts them.
"""

from contextlib import nullcontext
from pathlib import Path

import click

from src.config.db import get_engine
from src.core.jobs import LANES, BACKGROUND, INTERACTIVE, JobHandler, job_store
from src.core.jobs.demand import publish_demand
from src.core.jobs.sweep import Sweeper
from src.core.jobs.worker import Worker
from src.core.services import service_registry
from src.core.topology.discovery import Manifests, Readings
from src.utils.logger import logger


def _plugins_are_up() -> None:
    """Bring the plugins up before any work is claimed.

    Left until the first job needed one, a plugin that decides whether work is
    done at all is absent for that job and present for every one after it.
    """
    import asyncio
    from pathlib import Path

    from src.core.plugins import plugin_manager

    import src as core

    async def load() -> None:
        plugin_manager.add_plugin_directory(Path(core.__file__).parent / "plugins")
        await plugin_manager.load_all_plugins()
        await plugin_manager.initialize_plugins()
        await plugin_manager.start_plugins()

    asyncio.run(load())


@click.command(name="work")
@click.option(
    "--lane",
    default=INTERACTIVE,
    type=click.Choice((*LANES, "all")),
    help="Which lane this worker takes. Lanes are named by who is waiting: "
    "interactive, background, or batch. Use all to rotate across them.",
)
@click.option("--name", default="", help="What this worker calls itself in the logs.")
@click.option(
    "--poll", default=1.0, help="Seconds between looks at the queue when it is empty."
)
@click.option(
    "--max-jobs",
    default=0,
    help="Stop after this many jobs so a fresh process takes over. Zero never stops.",
)
@click.option(
    "--max-time",
    default=0.0,
    help="Stop after this many seconds, for the same reason. Zero never stops.",
)
@click.option(
    "--idle-timeout",
    type=click.FloatRange(min=0),
    default=0.0,
    help="Exit after this many seconds without work. Zero keeps polling.",
)
@click.option(
    "--demand-file",
    type=click.Path(dir_okay=False, path_type=Path),
    help="Publish worker demand for the database queue to this local file.",
)
@click.option(
    "--print-demand",
    is_flag=True,
    help="Print the required worker count and exit without claiming work.",
)
def work_command(
    lane, name, poll, max_jobs, max_time, idle_timeout, demand_file, print_demand
):
    """Claim jobs from the selected lanes."""
    if get_engine() is None:
        raise click.ClickException(
            "There is no database here, so there is no queue to work. "
            "Background work runs in the request that asked for it instead."
        )

    lanes = LANES if lane == "all" else (lane,)
    if print_demand:
        measure = getattr(job_store(), "worker_demand", None)
        if not callable(measure):
            raise click.ClickException("This queue cannot report worker demand.")
        click.echo(measure(lanes))
        return

    _plugins_are_up()
    store = job_store()
    # Imported here: at module scope these load a model client into every command.
    from src.events.delivery import Deliveries
    from src.events.review_posting import ReviewPosting
    from src.events.review_previews import ReviewPreviews

    sweeper = Sweeper(store)
    service_registry.contribute(JobHandler, sweeper, "sourceant_core")
    from src.core.event_delivery import EventDelivery

    service_registry.contribute(JobHandler, EventDelivery(), "sourceant_core")
    service_registry.contribute(JobHandler, Deliveries(), "sourceant_core")
    service_registry.contribute(JobHandler, ReviewPosting(), "sourceant_core")
    service_registry.contribute(JobHandler, ReviewPreviews(), "sourceant_core")
    service_registry.contribute(JobHandler, Manifests(), "sourceant_core")
    service_registry.contribute(JobHandler, Readings(), "sourceant_core")
    if BACKGROUND in lanes:
        sweeper.arrange(store)

    worker = Worker(store, lanes, name=name, poll_seconds=poll)
    worker.attend()
    logger.info(
        f"{worker.name} is working the {lane} lane"
        if lane != "all"
        else f"{worker.name} is working all lanes"
    )
    publisher = nullcontext()
    if demand_file:
        if not callable(getattr(store, "worker_demand", None)):
            raise click.ClickException("This queue cannot report worker demand.")
        publisher = publish_demand(demand_file, lambda: store.worker_demand(lanes))
    with publisher:
        done = worker.work(
            max_jobs=max_jobs, max_time=max_time, idle_timeout=idle_timeout
        )
    logger.info(f"{worker.name} stopped after {done} jobs")

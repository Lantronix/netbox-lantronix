# Shared code: this file is the same in netbox-lantronix and nautobot-app-ssot-lantronix.
# scripts/check_shared.py fails CI when the copies differ, so change both.
"""Find an SLC's exact model when Percepxion's own data fits several.

Percepxion reports an SLC as its serial port count, so units that differ only in their power
supply, an SLC 9000's Ethernet switch module or an SLC 8000's network ports look the same. The
unit's ``show sysconfig`` output settles it. ``SysconfigReader`` uses output Percepxion already
holds and, for units that have none, asks Percepxion to run the command once and waits a short
time for the answer. An EMG's model number already names its modules, so it's never asked.

The client can start no other command (``PercepxionClient.request_sysconfig``). A unit is asked
only when nothing else settles its type, only while it's Connected, and at most once a day.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable
from datetime import UTC, datetime

from .client import PartialData, PercepxionUnavailable
from .records import PxDevice, _to_timestamp
from .resolver import parse_sysconfig, sku_from_sysconfig

BATCH = 50  # units per Percepxion job
WAIT_SECONDS = 90  # for all answers together; lab units took 15 to 50 seconds
POLL_SECONDS = 5
ASK_AGAIN_SECONDS = 24 * 60 * 60
OUTPUTS_TRIED = 3  # newest jobs looked at per unit: a newer one may have no output for it

ADD_RULE = "add a model rule"


class SysconfigReader:
    """Callable: Percepxion device ID -> device-type slug, or None. Nothing is fetched until
    the first call. ``log`` needs ``info`` and ``warning``."""

    def __init__(
        self,
        client,
        org: str | None,
        log,
        ask: bool = False,
        taa: bool = False,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self._client, self._org, self._log, self._ask = client, org, log, ask
        self._taa = taa  # the SLC 8000 units are the TAA version, which nothing reports
        self._clock, self._sleep = clock, sleep
        self._jobs: dict[str, list[tuple[str, str, bool]]] | None = None
        self._search_failed = False
        self._answers: dict[str, str | None] = {}  # units with output; None: it settles nothing
        self._no_output: set[str] = set()
        self._asked: set[str] = set()
        self._refused = False

    def __call__(self, device_id: str) -> str | None:
        if device_id in self._answers:
            return self._answers[device_id]
        if device_id in self._no_output:
            return None
        self._no_output.add(device_id)
        try:
            # A project_admin session gets HTTP 400 on job and telemetry searches without
            # tenant_id; tenant_user sessions accept it too.
            jobs = self._job_list().get(device_id) or []
            for job_id, *_ in [j for j in jobs if j[2]][:OUTPUTS_TRIED]:
                text = self._client.cli_output(job_id, device_id, self._org)
                if text:
                    self._answers[device_id] = sku_from_sysconfig(parse_sysconfig(text), self._taa)
                    return self._answers[device_id]
        except (PercepxionUnavailable, PartialData) as exc:
            # One unreadable result must not stop the sync: the model rules are next.
            self._log.warning(f"Stored show sysconfig output unavailable for {device_id}: {exc}")
        return None

    def _job_list(self) -> dict[str, list[tuple[str, str, bool]]]:
        if self._jobs is None:
            self._jobs = {}  # a failed search isn't retried for every device
            try:
                self._jobs = self._client.sysconfig_jobs(self._org)
            except (PercepxionUnavailable, PartialData):
                self._search_failed = True
                raise
        return self._jobs

    def _asked_lately(self, device_id: str) -> bool:
        now = self._clock()
        times = (_to_timestamp(j[1]) for j in (self._jobs or {}).get(device_id) or [])
        return any(t is not None and now - t < ASK_AGAIN_SECONDS for t in times)

    def ask(self, devices: Iterable[PxDevice]) -> bool:
        """Run ``show sysconfig`` on the given units that can be asked, and wait for output.
        True when at least one answered, so their types are worth resolving again."""
        if not self._ask or self._search_failed:
            return False
        ids = [
            d.device_id
            for d in devices
            if d.status.strip().lower() == "connected"
            and d.device_id not in self._answers
            and not self._asked_lately(d.device_id)
        ]
        if not ids:
            return False
        batches: dict[str, list[str]] = {}
        try:
            for i in range(0, len(ids), BATCH):
                batch = ids[i : i + BATCH]
                batches[self._client.request_sysconfig(batch, self._org)] = batch
                self._asked.update(batch)
        except PercepxionUnavailable as exc:
            self._refused = not batches
            self._log.warning(f"Percepxion didn't start show sysconfig: {exc}")
        if not batches:
            return False
        self._log.info(f"Asked {len(self._asked)} console server(s) for their exact model")
        answered = self._wait(batches)
        self._log.info(f"{answered} of {len(self._asked)} answered")
        return answered > 0

    def _wait(self, batches: dict[str, list[str]]) -> int:
        deadline = self._clock() + WAIT_SECONDS
        counts = dict.fromkeys(batches, 0)
        while True:
            for job_id, batch in batches.items():
                if counts[job_id] >= len(batch):
                    continue
                try:
                    counts[job_id] = self._client.cli_output_count(job_id, batch, self._org)
                except PercepxionUnavailable:
                    pass  # not ready or a passing error: the deadline ends the wait
            if sum(counts.values()) >= len(self._asked) or self._clock() >= deadline:
                break
            self._sleep(POLL_SECONDS)
        created = datetime.fromtimestamp(self._clock(), UTC).isoformat()
        jobs = self._jobs if self._jobs is not None else {}
        for job_id, batch in batches.items():
            for device_id in batch:
                entry = (job_id, created, counts[job_id] > 0)
                jobs[device_id] = [entry, *(jobs.get(device_id) or [])]
        self._jobs = jobs
        self._no_output -= self._asked
        return sum(counts.values())

    def hint(self, device: PxDevice) -> str:
        """What settles this unit's type, for the message that says it's ambiguous."""
        if device.device_id in self._answers:
            return f"Its show sysconfig output doesn't settle it; {ADD_RULE}."
        if not self._ask or self._search_failed:
            return f"Run show sysconfig on the device from Percepxion, or {ADD_RULE}."
        if self._refused:
            return (
                "Percepxion refused to run show sysconfig for this account; check its role, "
                f"or {ADD_RULE}."
            )
        if device.device_id in self._asked or self._asked_lately(device.device_id):
            return (
                "Percepxion was asked for its exact model and a later sync uses the answer; "
                f"to settle it now, {ADD_RULE}."
            )
        if device.status.strip().lower() != "connected":
            return (
                "It isn't connected to Percepxion; a sync reads its exact model once it "
                f"reconnects. To settle it now, {ADD_RULE}."
            )
        return f"Run show sysconfig on the device from Percepxion, or {ADD_RULE}."

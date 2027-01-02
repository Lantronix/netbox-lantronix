# Shared code: this file is the same in netbox-lantronix and nautobot-app-ssot-lantronix.
# scripts/check_shared.py fails CI when the copies differ, so change both.
"""Reading and asking for an SLC's exact model."""

import logging

import pytest

from netbox_lantronix.percepxion.client import PartialData, PercepxionUnavailable
from netbox_lantronix.percepxion.identify import BATCH, WAIT_SECONDS, SysconfigReader
from netbox_lantronix.percepxion.records import PxDevice

NOW = 1_800_000_000.0  # 2027-01-15T08:00:00Z
OLD, RECENT = "2027-01-10T08:00:00Z", "2027-01-15T02:00:00.123456789Z"
SLC9032_16E = "Model: SLC9032-16E   Power Supply: AC, 2 power supplies\\n"
SLC9032_DC = "Model: SLC9032   Power Supply: DC, 2 power supplies\\n"
NO_POWER = "Model: SLC9032   Power Supply: unknown\\n"
log = logging.getLogger("test")


def unit(pxid="A", status="Connected"):
    return PxDevice(pxid, pxid, "1", "SLC9032", 32, 0, frozenset({"o"}), None, "SLC", status=status)


class Px:
    """Percepxion: stored jobs and output, and units that answer after some seconds."""

    def __init__(self, jobs=None, output=None, answers=None, after=30):
        self.jobs, self.output = jobs or {}, output or {}
        self.answers, self.after = answers or {}, after
        self.asked, self.reads, self.now = [], 0, NOW
        self.refuse = self.search_error = None

    def sysconfig_jobs(self, org):
        assert org == "o"
        if self.search_error:
            raise self.search_error
        return {k: list(v) for k, v in self.jobs.items()}

    def cli_output(self, job_id, pxid, org):
        self.reads += 1
        if job_id.startswith("new"):
            return self.answers.get(pxid) if self.now >= NOW + self.after else None
        return self.output.get((job_id, pxid))

    def request_sysconfig(self, ids, org):
        if self.refuse:
            raise self.refuse
        self.asked.append(list(ids))
        return f"new{len(self.asked)}"

    def cli_output_count(self, job_id, ids, org):
        return sum(1 for i in ids if i in self.answers) if self.now >= NOW + self.after else 0

    def sleep(self, seconds):
        self.now += seconds


def reader(px, ask=True, taa=False):
    return SysconfigReader(px, "o", log, ask=ask, taa=taa, clock=lambda: px.now, sleep=px.sleep)


def test_stored_output_is_used_without_asking():
    px = Px({"A": [("j1", OLD, True)]}, {("j1", "A"): SLC9032_16E})
    r = reader(px)
    assert r("A") == "lantronix-slc9032-16e"
    assert r.ask([unit()]) is False and px.asked == []


def test_a_newer_job_without_output_for_the_unit_falls_back_to_an_older_one():
    # "1 Waiting 2 Completed": this unit is the one still waiting.
    jobs = {"A": [("j2", RECENT, True), ("j1", OLD, True)]}
    assert reader(Px(jobs, {("j1", "A"): SLC9032_DC}))("A") == "lantronix-slc9032-dc"


def test_a_unit_with_no_output_is_asked_and_resolves_in_the_same_run():
    px = Px(answers={"A": SLC9032_16E, "B": SLC9032_DC})
    r = reader(px)
    assert r("A") is None and r("B") is None
    assert r.ask([unit("A"), unit("B")]) is True
    assert px.asked == [["A", "B"]]  # one job for both
    assert (r("A"), r("B")) == ("lantronix-slc9032-16e", "lantronix-slc9032-dc")
    assert px.now < NOW + WAIT_SECONDS  # stops waiting once everyone answered


def test_waiting_ends_and_the_unit_isnt_asked_again_for_a_day():
    px = Px(after=10_000)
    r = reader(px)
    r("A")
    assert r.ask([unit()]) is False
    assert NOW + WAIT_SECONDS <= px.now <= NOW + WAIT_SECONDS + 10
    assert r("A") is None and "a later sync uses the answer" in r.hint(unit())
    px = Px({"A": [("new1", RECENT, False)]})
    r = reader(px)
    r("A")
    assert r.ask([unit()]) is False and px.asked == []
    px = Px({"A": [("j1", OLD, False)]}, answers={"A": SLC9032_16E})
    r = reader(px)
    r("A")
    assert r.ask([unit()]) is True


def test_one_answer_of_two_is_used():
    px = Px(answers={"A": SLC9032_16E})
    r = reader(px)
    assert r.ask([unit("A"), unit("B")]) is True
    assert r("A") == "lantronix-slc9032-16e" and r("B") is None


@pytest.mark.parametrize("status", ["Disconnected", "", "Registered"])
def test_only_connected_units_are_asked(status):
    px = Px(answers={"A": SLC9032_16E})
    r = reader(px)
    assert r("A") is None and r.ask([unit(status=status)]) is False
    assert px.asked == [] and "once it reconnects" in r.hint(unit(status=status))


def test_off_never_asks():
    px = Px(answers={"A": SLC9032_16E})
    r = reader(px, ask=False)
    assert r("A") is None and r.ask([unit()]) is False and px.asked == []
    assert r.hint(unit()).startswith("Run show sysconfig")


def test_output_that_settles_nothing_isnt_asked_for_again():
    px = Px({"A": [("j1", OLD, True)]}, {("j1", "A"): NO_POWER})
    r = reader(px)
    assert r("A") is None and r.ask([unit()]) is False and px.asked == []
    assert "doesn't settle it" in r.hint(unit())


def test_a_refused_request_is_reported_not_raised(caplog):
    px = Px()
    px.refuse = PercepxionUnavailable("POST /v1/job/jobgroup/create not authorized (HTTP 403)")
    r = reader(px)
    r("A")
    with caplog.at_level(logging.WARNING):
        assert r.ask([unit()]) is False
    assert "HTTP 403" in caplog.text and "check its role" in r.hint(unit())


@pytest.mark.parametrize("error", [PercepxionUnavailable("x"), PartialData("x", 1)])
def test_a_failed_job_search_is_tried_once_and_stops_asking(error, caplog):
    # Without the job list there's no telling who was asked today.
    px = Px(answers={"A": SLC9032_16E})
    px.search_error = error
    r = reader(px)
    with caplog.at_level(logging.WARNING):
        assert r("A") is None and r("B") is None
    assert len(caplog.records) == 1
    assert r.ask([unit("A"), unit("B")]) is False and px.asked == []


def test_large_fleets_are_asked_in_batches():
    ids = [f"D{i}" for i in range(BATCH + 1)]
    px = Px(answers=dict.fromkeys(ids, SLC9032_16E))
    r = reader(px)
    assert r.ask([unit(i) for i in ids]) is True
    assert [len(b) for b in px.asked] == [BATCH, 1]
    assert {r(i) for i in ids} == {"lantronix-slc9032-16e"}


def test_unresolved_units_are_read_once_per_run():
    px = Px({"A": [("j1", OLD, True)]})
    r = reader(px)
    r("A"), r("A")
    assert px.reads == 1


@pytest.mark.parametrize(
    ("taa", "slug"), [(False, "lantronix-slc80322201s"), (True, "lantronix-slc80322201g")]
)
def test_an_slc8000_is_asked_like_an_slc9000(taa, slug):
    answer = (
        "Model: SLC8032   Power Supply: AC, 2 power supplies\\n"
        "I/O Module Type(s): RJ45-16, RJ45-16, \\nNIC Board Type: N/A\\n"
    )
    px = Px(answers={"A": answer})
    r = reader(px, taa=taa)
    assert r("A") is None and r.ask([unit()]) is True
    assert r("A") == slug

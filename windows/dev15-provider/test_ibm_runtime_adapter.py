"""Offline tests for the IBM Qiskit Runtime V2 protocol adapter. No network or SDK imports."""

import unittest

from ibm_runtime_adapter import OfflineIbmRuntimeJob, RuntimeTransportError


class Clock:
    def __init__(self, constant=False):
        self.time, self.constant, self.sleeps = 0, constant, []

    def now(self):
        return self.time

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        if not self.constant:
            self.time += seconds


class Transport:
    def __init__(self, statuses=(), results=(), cancels=()):
        self.queues = {"status": list(statuses), "result": list(results), "cancel": list(cancels)}
        self.calls = []

    def _take(self, op, job_id):
        self.calls.append((op, job_id))
        val = self.queues[op].pop(0)
        if isinstance(val, Exception):
            raise val
        return val

    def status(self, job_id):
        val = self._take("status", job_id)
        return {"status": val} if isinstance(val, str) else val

    def result(self, job_id):
        return self._take("result", job_id)

    def cancel(self, job_id):
        return self._take("cancel", job_id)


def make_handle(primitive="sampler_v2", mode="job", state="submitted"):
    return {
        "schema": 1,
        "source_id": "ibm052-session",
        "provider": "ibm-runtime",
        "backend": "ibm_kingston",
        "mode": mode,
        "primitive": primitive,
        "job_id": "crn-job-123" if state == "submitted" else None,
        "client_correlation_id": None if state == "submitted" else "corr-99",
        "submission_state": state,
    }


class IbmRuntimeAdapterTests(unittest.TestCase):
    def test_sampler_v2_asymmetric_bit_order_and_handle_roundtrip(self):
        clock = Clock()
        transport = Transport(
            statuses=["INITIALIZING", "QUEUED", "RUNNING", "DONE"],
            results=[{"primitive": "sampler_v2", "pubs": [{"10": 7, "00": 3}]}],
        )
        job = OfflineIbmRuntimeJob(make_handle("sampler_v2", "batch"), transport, clock.now, clock.sleep)
        restored = OfflineIbmRuntimeJob.from_handle(job.export_handle(), transport, clock.now, clock.sleep)
        state = restored.poll(10, 1, 10)
        self.assertEqual(state["history"], ["INITIALIZING", "QUEUED", "RUNNING", "DONE"])
        self.assertEqual(state["local_wait_state"], "finished")
        res = restored.fetch_sampler_results([{"width": 2, "shots": 10, "bit_order": "lsb_left"}])
        self.assertEqual(res["result_state"], "available")
        pub = res["result_evidence"]["pubs"][0]
        self.assertEqual(pub["canonical"], (("00", 3), ("01", 7)))
        # Mutating returned snapshot must not affect internal evidence.
        res["result_evidence"]["pubs"] = ()
        self.assertEqual(restored.snapshot()["result_evidence"]["pubs"][0], pub)

    def test_estimator_v2_session_and_cancel_after_done_noop(self):
        clock = Clock()
        transport = Transport(
            statuses=["RUNNING", "DONE"],
            results=[{"primitive": "estimator_v2", "pubs": [{"evs": -1.25, "stds": 0.02}]}],
        )
        job = OfflineIbmRuntimeJob(make_handle("estimator_v2", "session"), transport, clock.now, clock.sleep)
        self.assertEqual(job.poll(5, 1, 5)["remote_state"], "DONE")
        res = job.fetch_estimator_results(1)
        self.assertEqual(res["result_evidence"]["pubs"][0], {"evs": -1.25, "stds": 0.02})
        self.assertEqual(job.cancel()["cancellation_request"], "not_requested")
        self.assertEqual([op for op, _ in transport.calls], ["status", "status", "result"])

    def test_unhashable_status_and_terminal_conflict_and_errors(self):
        clock = Clock()
        transport = Transport(statuses=[{"status": []}])
        job = OfflineIbmRuntimeJob(make_handle(), transport, clock.now, clock.sleep)
        snap = job.poll(5, 1, 5)
        self.assertEqual((snap["local_wait_state"], snap["last_error"]["category"]), ("error", "invalid_status"))

        transport2 = Transport(statuses=["DONE", "ERROR"])
        job2 = OfflineIbmRuntimeJob(make_handle(), transport2, clock.now, clock.sleep)
        job2.poll(5, 1, 5)
        conflict = job2.poll(5, 1, 5)
        self.assertEqual((conflict["local_wait_state"], conflict["remote_state"]), ("conflict", "DONE"))

        transport3 = Transport(cancels=[RuntimeTransportError(403)])
        job3 = OfflineIbmRuntimeJob(make_handle(), transport3, clock.now, clock.sleep)
        csnap = job3.cancel()
        self.assertEqual((csnap["cancellation_request"], csnap["last_error"]["http_status"]), ("rejected", 403))

        with self.assertRaisesRegex(ValueError, "invalid encoded handle"):
            OfflineIbmRuntimeJob.from_handle('{"schema":1,"schema":1}', transport, clock.now, clock.sleep)


if __name__ == "__main__":
    unittest.main(verbosity=2)

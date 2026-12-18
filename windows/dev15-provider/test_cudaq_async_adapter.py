"""Offline tests for the CUDA-Q asynchronous REST job adapter. No SDK/network imports."""

import unittest

from cudaq_async_adapter import CudaqTransportError, OfflineCudaqAsyncJob


class Clock:
    def __init__(self):
        self.time, self.sleeps = 0, []

    def now(self):
        return self.time

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.time += seconds


class Transport:
    def __init__(self, statuses=(), results=(), cancels=()):
        self.queues = {"get_job": list(statuses), "get_result": list(results), "cancel_job": list(cancels)}
        self.calls = []

    def _take(self, op, job_id):
        self.calls.append((op, job_id))
        val = self.queues[op].pop(0)
        if isinstance(val, Exception):
            raise val
        return val

    def get_job(self, job_id):
        val = self._take("get_job", job_id)
        return {"status": val} if isinstance(val, str) else val

    def get_result(self, job_id):
        return self._take("get_result", job_id)

    def cancel_job(self, job_id):
        return self._take("cancel_job", job_id)


def make_handle(target="qbraid:qbraid:sim:qir-sv", kind="sample", state="submitted"):
    return {
        "schema": 1,
        "source_id": "qb035-async",
        "provider": "cudaq-rest",
        "target": target,
        "kind": kind,
        "job_id": "cudaq-job-42" if state == "submitted" else None,
        "submission_state": state,
    }


class CudaqAsyncAdapterTests(unittest.TestCase):
    def test_sample_and_observe_roundtrip(self):
        clock = Clock()
        t_sample = Transport(["QUEUED", "COMPLETED"], [{"kind": "sample", "counts": {"10": 6, "00": 4}}])
        job = OfflineCudaqAsyncJob.from_handle(
            OfflineCudaqAsyncJob(make_handle(kind="sample"), t_sample, clock.now, clock.sleep).export_handle(),
            t_sample, clock.now, clock.sleep,
        )
        self.assertEqual(job.poll(5, 1, 5)["remote_state"], "COMPLETED")
        res = job.fetch_sample_counts({"width": 2, "shots": 10, "bit_order": "lsb_left"})
        self.assertEqual(res["result_evidence"]["canonical"], (("00", 4), ("01", 6)))

        t_obs = Transport(["COMPLETED"], [{"kind": "observe", "expectation": -0.715}])
        obs = OfflineCudaqAsyncJob(make_handle(kind="observe"), t_obs, clock.now, clock.sleep)
        obs.poll(5, 1, 5)
        ores = obs.fetch_observe_energy()
        self.assertEqual(ores["result_evidence"], {"kind": "observe", "expectation": -0.715})

    def test_local_non_serializable_target_rejected(self):
        clock = Clock()
        t = Transport()
        for local_target in ("qpp-cpu", "density-matrix-cpu", "tensornet"):
            with self.subTest(target=local_target), self.assertRaisesRegex(ValueError, "not serializable"):
                OfflineCudaqAsyncJob(make_handle(target=local_target), t, clock.now, clock.sleep)

    def test_unhashable_status_and_failures(self):
        clock = Clock()
        t = Transport(statuses=[{"status": []}], cancels=[CudaqTransportError(404)])
        job = OfflineCudaqAsyncJob(make_handle(), t, clock.now, clock.sleep)
        self.assertEqual(job.poll(5, 1, 5)["last_error"]["category"], "invalid_status")
        self.assertEqual(job.cancel()["cancellation_request"], "rejected")

        t2 = Transport(statuses=["COMPLETED"], results=[{"kind": "sample", "counts": {"00": 9}}])
        job2 = OfflineCudaqAsyncJob(make_handle(), t2, clock.now, clock.sleep)
        job2.poll(5, 1, 5)
        bad = job2.fetch_sample_counts({"width": 2, "shots": 10, "bit_order": "msb_left"})
        self.assertEqual(bad["result_state"], "invalid")


if __name__ == "__main__":
    unittest.main(verbosity=2)

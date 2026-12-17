"""Offline tests for Pulser, Bloqade, and IBM dynamic timing validators."""

import math
import unittest

from pulse_analog_adapter import (
    unsupported_live_workflow,
    validate_bloqade_program,
    validate_ibm_timing_schedule,
    validate_pulser_sequence,
)


class PulseAnalogAdapterTests(unittest.TestCase):
    def test_pulser_six_atom_sequence_and_limits(self):
        coords = [(i * 6.0, 0.0) for i in range(6)]
        limits = {
            "min_atom_distance_um": 4.0,
            "max_radial_distance_um": 35.0,
            "clock_period_ns": 4,
            "max_rabi_rad_us": 12.56,
            "min_detuning_rad_us": -125.0,
            "max_detuning_rad_us": 125.0,
            "rydberg_c6_rad_um6_us": 5420158.53 / (2 * math.pi),
        }
        pulses = [{"duration_ns": 400, "amplitude_rad_us": 6.28, "detuning_rad_us": 0.0},
                  {"duration_ns": 600, "amplitude_rad_us": 0.0, "detuning_rad_us": 2.0}]
        summary = validate_pulser_sequence(coords, pulses, limits)
        self.assertEqual((summary["atom_count"], summary["total_duration_ns"]), (6, 1000))
        self.assertAlmostEqual(summary["min_pairwise_distance_um"], 6.0)
        self.assertFalse(summary["execution_performed"])
        with self.assertRaisesRegex(ValueError, "minimum separation"):
            validate_pulser_sequence([(0.0, 0.0), (2.0, 0.0)], pulses, limits)
        with self.assertRaisesRegex(ValueError, "clock period"):
            validate_pulser_sequence(coords, [{"duration_ns": 401, "amplitude_rad_us": 1.0, "detuning_rad_us": 0.0}], limits)

    def test_bloqade_program_validation(self):
        limits = {"shots": 10, "min_time_step_us": 0.05, "max_rabi_rad_us": 15.8,
                  "min_detuning_rad_us": -125.0, "max_detuning_rad_us": 125.0}
        ok = validate_bloqade_program([(0, 0), (5, 0), (10, 0)], [0.0, 0.4, 3.6, 4.0], [0.0, 10.0, 10.0, 0.0],
                                      [0.0, 0.4, 3.6, 4.0], [-5.0, -5.0, 5.0, 5.0], limits)
        self.assertEqual((ok["atom_count"], ok["duration_us"], ok["shots"]), (3, 4.0, 10))
        with self.assertRaisesRegex(ValueError, "duration"):
            validate_bloqade_program([(0, 0)], [0.0, 1.0], [0.0, 1.0], [0.0, 2.0], [0.0, 0.0], limits)

    def test_ibm_timing_schedule_validation(self):
        instrs = [
            {"kind": "play", "channel": "d0", "start_sample": 0, "duration_samples": 160},
            {"kind": "delay", "channel": "d0", "start_sample": 160, "duration_samples": 64},
            {"kind": "acquire", "channel": "m0", "start_sample": 224, "duration_samples": 128},
        ]
        sched = validate_ibm_timing_schedule(0.222, instrs, alignment=16)
        self.assertEqual((sched["total_samples"], sched["channels"]), (352, ("d0", "m0")))
        with self.assertRaisesRegex(ValueError, "alignment"):
            validate_ibm_timing_schedule(0.222, [{"kind": "delay", "channel": "d0", "start_sample": 8, "duration_samples": 16}])
        with self.assertRaisesRegex(ValueError, "overlap"):
            validate_ibm_timing_schedule(0.222, [instrs[0], {"kind": "delay", "channel": "d0", "start_sample": 128, "duration_samples": 16}])
        self.assertFalse(unsupported_live_workflow("aquila-hardware")["supported_locally"])


if __name__ == "__main__":
    unittest.main(verbosity=2)

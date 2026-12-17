"""Verify QB-022 Bell and GHZ Qiskit circuits locally on AerSimulator."""
import json
import math

import numpy as np
from qiskit.quantum_info import Statevector
from qiskit_aer import AerSimulator


def verify(bell, ghz):
    b_sv = Statevector.from_instruction(bell.remove_final_measurements(inplace=False)).data
    b_exp = np.array([1, 0, 0, 1]) / math.sqrt(2)
    b_res = float(np.max(np.abs(b_sv - b_exp)))
    g_sv = Statevector.from_instruction(ghz.remove_final_measurements(inplace=False)).data
    g_exp = np.zeros(8, dtype=complex); g_exp[[0, 7]] = 1 / math.sqrt(2)
    g_res = float(np.max(np.abs(g_sv - g_exp)))
    if b_res > 1e-12 or g_res > 1e-12:
        raise AssertionError((b_res, g_res))
    sim = AerSimulator()
    b_counts = sim.run(bell, shots=100, seed_simulator=11).result().get_counts()
    g_counts = sim.run(ghz, shots=100, seed_simulator=11).result().get_counts()
    if sum(b_counts.values()) != 100 or not set(b_counts) <= {"00", "11"}:
        raise AssertionError(b_counts)
    if sum(g_counts.values()) != 100 or not set(g_counts) <= {"000", "111"}:
        raise AssertionError(g_counts)
    return {"accepted": True, "bell_residual": b_res, "ghz_residual": g_res, "bell_counts": b_counts, "ghz_counts": g_counts}


if __name__ == "__main__":
    print(json.dumps(verify(bell, ghz), allow_nan=False))

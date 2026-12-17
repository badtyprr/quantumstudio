"""Verify QB-025 Bell state construction locally."""
import json
import math

import numpy as np
from qiskit.quantum_info import Statevector
from qiskit_aer import AerSimulator


def verify(circuit):
    sv = Statevector.from_instruction(circuit.remove_final_measurements(inplace=False)).data
    expected = np.array([1, 0, 0, 1]) / math.sqrt(2)
    residual = float(np.max(np.abs(sv - expected)))
    if residual > 1e-12:
        raise AssertionError(residual)
    counts = AerSimulator().run(circuit, shots=200, seed_simulator=1234).result().get_counts()
    if sum(counts.values()) != 200 or not set(counts) <= {"00", "11"}:
        raise AssertionError(counts)
    return {"accepted": True, "residual": residual, "counts": counts}


if __name__ == "__main__":
    print(json.dumps(verify(circuit), allow_nan=False))

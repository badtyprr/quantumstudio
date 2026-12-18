"""Verify QB-024 Cirq and Qiskit Bell constructions plus local Braket simulation."""
import json
import math

import cirq
import numpy as np
from braket.devices import LocalSimulator
from qiskit.quantum_info import Statevector
from qbraid.transpiler import transpile


def verify(bell_circuit, qiskit_qc):
    c_sv = cirq.Simulator(dtype=np.complex128).simulate(bell_circuit[:-1]).final_state_vector
    expected = np.array([1, 0, 0, 1]) / math.sqrt(2)
    cirq_res = float(np.max(np.abs(c_sv - expected)))
    q_sv = Statevector.from_instruction(qiskit_qc.remove_final_measurements(inplace=False)).data
    qiskit_res = float(np.max(np.abs(q_sv - expected)))
    if cirq_res > 1e-12 or qiskit_res > 1e-12:
        raise AssertionError((cirq_res, qiskit_res))
    braket_bell = transpile(qiskit_qc, "braket")
    counts = {str(k): int(v) for k, v in LocalSimulator().run(braket_bell, shots=1000).result().measurement_counts.items()}
    if sum(counts.values()) != 1000 or not set(counts) <= {"00", "11"}:
        raise AssertionError(counts)
    return {"accepted": True, "cirq_residual": cirq_res, "qiskit_residual": qiskit_res, "braket_counts": counts}


if __name__ == "__main__":
    print(json.dumps(verify(bell_circuit, qiskit_qc), allow_nan=False))

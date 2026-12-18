"""Verify QB-032 Pytket Bell circuit locally via OpenQASM 2 and Qiskit Statevector."""
import json
import math

import numpy as np
from pytket.qasm import circuit_to_qasm_str
from qiskit import QuantumCircuit
from qiskit.quantum_info import Statevector


def verify(circuit):
    qasm2 = circuit_to_qasm_str(circuit)
    qiskit_bell = QuantumCircuit.from_qasm_str(qasm2)
    sv = Statevector.from_instruction(qiskit_bell.remove_final_measurements(inplace=False))
    expected = np.array([1, 0, 0, 1]) / math.sqrt(2)
    residual = float(np.max(np.abs(sv.data - expected)))
    if residual > 1e-12:
        raise AssertionError(residual)
    counts = {str(k): int(v) for k, v in sv.sample_counts(100, qargs=[0, 1]).items()}
    if sum(counts.values()) != 100 or not set(counts) <= {"00", "11"}:
        raise AssertionError(counts)
    return {"accepted": True, "residual": residual, "counts": counts}


if __name__ == "__main__":
    print(json.dumps(verify(circuit), allow_nan=False))

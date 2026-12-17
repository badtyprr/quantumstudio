"""Verify QB-033 Rigetti OpenQASM 3 source: unchanged undeclared-gate rejection and disclosed stdgates.inc check."""
import json
import math

import numpy as np
from braket.circuits import Circuit as BraketCircuit
from braket.devices import LocalSimulator
from braket.default_simulator.state_vector_simulator import StateVectorSimulator
from qiskit.quantum_info import Statevector
from qbraid.transpiler import transpile


def verify(program):
    rejected_without_include = False
    try:
        BraketCircuit.from_ir(program.strip())
    except ValueError:
        rejected_without_include = True
    if not rejected_without_include:
        raise AssertionError("Expected rejection for undeclared standard gates")
    adapted = program.strip().replace("OPENQASM 3.0;", "OPENQASM 3.0;\ninclude \"stdgates.inc\";", 1)
    qiskit_bell = transpile(adapted, "qiskit")
    sv = Statevector.from_instruction(qiskit_bell.remove_final_measurements(inplace=False)).data
    expected = np.array([1, 0, 0, 1]) / math.sqrt(2)
    residual = float(np.max(np.abs(sv - expected)))
    if residual > 1e-12:
        raise AssertionError(residual)
    braket_bell = transpile(adapted, "braket")
    counts = {str(k): int(v) for k, v in LocalSimulator(StateVectorSimulator()).run(braket_bell, shots=100).result().measurement_counts.items()}
    if sum(counts.values()) != 100 or not set(counts) <= {"00", "11"}:
        raise AssertionError(counts)
    return {"accepted": True, "rejected_without_include": True, "residual": residual, "counts": counts}


if __name__ == "__main__":
    print(json.dumps(verify(program), allow_nan=False))

"""Verify QB-016 OpenQASM 3 GHZ programs locally using qBraid transpilation to Braket."""
import json
import math

from braket.devices import LocalSimulator
from braket.default_simulator.state_vector_simulator import StateVectorSimulator
from qbraid.transpiler import transpile


def check_ghz(qasm_source, width, device):
    ir_source = qasm_source.strip()
    if 'stdgates.inc' not in ir_source:
        ir_source = ir_source.replace('OPENQASM 3.0;', 'OPENQASM 3.0;\ninclude "stdgates.inc";', 1)
    unmeasured = "\n".join(line for line in ir_source.splitlines() if "measure" not in line)
    state_circ = transpile(unmeasured, "braket")
    state_circ.state_vector()
    sv = [complex(v) for v in device.run(state_circ, shots=0).result().values[0]]
    expected = [0.0] * (1 << width)
    expected[0] = 1.0 / math.sqrt(2)
    expected[-1] = 1.0 / math.sqrt(2)
    residual = max(abs(a - b) for a, b in zip(sv, expected))
    if residual > 1e-12:
        raise AssertionError((width, residual))
    circ = transpile(ir_source, "braket")
    res = device.run(circ, shots=1000).result()
    counts = {str(k): int(v) for k, v in res.measurement_counts.items()}
    if sum(counts.values()) != 1000 or not set(counts) <= {"0" * width, "1" * width}:
        raise AssertionError((width, counts))
    return {"width": width, "residual": residual, "counts": counts}


def verify(qasm3_ghz, qasm3_ghz_alt):
    device = LocalSimulator(StateVectorSimulator())
    ghz3 = check_ghz(qasm3_ghz(), 3, device)
    ghz4 = check_ghz(qasm3_ghz_alt(), 4, device)
    return {"accepted": True, "ghz3": ghz3, "ghz4": ghz4}


if __name__ == "__main__":
    print(json.dumps(verify(qasm3_ghz, qasm3_ghz_alt), allow_nan=False))

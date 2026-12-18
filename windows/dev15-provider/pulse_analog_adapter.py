"""Deterministic local validators for Pulser, Bloqade neutral-atom, and IBM dynamic timing schedules."""

import math


def _finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def validate_pulser_sequence(register_coords, pulses, device_limits):
    """Validate neutral-atom 2D coordinates, Rydberg blockade geometry, and clock-aligned pulses."""
    if type(register_coords) is not list or len(register_coords) < 2:
        raise ValueError("Pulser register requires at least two atom coordinates")
    coords = []
    for pt in register_coords:
        if not isinstance(pt, (list, tuple)):
            raise ValueError("Atom coordinate must be a 2-tuple")
        if len(pt) != 2 or not _finite(pt[0]) or not _finite(pt[1]):
            raise ValueError("Atom coordinates must be finite 2D numbers")
        coords.append((float(pt[0]), float(pt[1])))
    min_dist = device_limits["min_atom_distance_um"]
    max_radius = device_limits["max_radial_distance_um"]
    if not _finite(min_dist) or min_dist <= 0 or not _finite(max_radius) or max_radius <= 0:
        raise ValueError("Invalid spatial device limits")
    for idx, (x, y) in enumerate(coords):
        if math.hypot(x, y) > max_radius:
            raise ValueError(f"Atom {idx} exceeds max radial distance")
    pairwise_min = math.inf
    for i in range(len(coords)):
        for j in range(i + 1, len(coords)):
            d = math.hypot(coords[i][0] - coords[j][0], coords[i][1] - coords[j][1])
            pairwise_min = min(pairwise_min, d)
            if d < min_dist:
                raise ValueError(f"Atoms {i} and {j} violate minimum separation")
    clock_ns = device_limits["clock_period_ns"]
    max_rabi = device_limits["max_rabi_rad_us"]
    min_det, max_det = device_limits["min_detuning_rad_us"], device_limits["max_detuning_rad_us"]
    c6 = device_limits["rydberg_c6_rad_um6_us"]
    if type(clock_ns) is not int or clock_ns <= 0 or not _finite(c6) or c6 <= 0:
        raise ValueError("Invalid Pulser clock or C6 constant")
    if type(pulses) is not list or not pulses:
        raise ValueError("At least one pulse is required")
    total_ns = 0
    max_omega = 0.0
    for idx, pulse in enumerate(pulses):
        if type(pulse) is not dict:
            raise ValueError(f"Pulse {idx} malformed")
        dur = pulse.get("duration_ns")
        omega = pulse.get("amplitude_rad_us")
        det = pulse.get("detuning_rad_us")
        if type(dur) is not int or dur <= 0 or dur % clock_ns != 0:
            raise ValueError(f"Pulse {idx} duration must be a positive multiple of clock period")
        if not _finite(omega) or omega < 0 or omega > max_rabi:
            raise ValueError(f"Pulse {idx} amplitude out of bounds")
        if not _finite(det) or det < min_det or det > max_det:
            raise ValueError(f"Pulse {idx} detuning out of bounds")
        total_ns += dur
        max_omega = max(max_omega, float(omega))
    blockade_um = (c6 / max_omega) ** (1.0 / 6.0) if max_omega > 0 else 0.0
    return {
        "atom_count": len(coords),
        "min_pairwise_distance_um": pairwise_min,
        "total_duration_ns": total_ns,
        "blockade_radius_um": blockade_um,
        "execution_performed": False,
    }


def validate_bloqade_program(atoms, rabi_times, rabi_values, detuning_times, detuning_values, limits):
    """Validate piecewise-linear Bloqade analog waveform schedules and shot limits."""
    if type(atoms) is not list or not atoms:
        raise ValueError("Bloqade register requires at least one atom")
    shots = limits["shots"]
    if type(shots) is not int or not 1 <= shots <= 10000:
        raise ValueError("Bloqade shot count must lie in 1..10000")
    min_step = limits["min_time_step_us"]
    if not _finite(min_step) or min_step <= 0:
        raise ValueError("Invalid minimum time step")

    def check_grid(times, values, lo, hi, label):
        if type(times) is not list or type(values) is not list or len(times) < 2 or len(times) != len(values):
            raise ValueError(f"{label} waveform requires matching times/values of length >= 2")
        if not _finite(times[0]) or times[0] != 0:
            raise ValueError(f"{label} waveform must start at t=0")
        for idx, (t, v) in enumerate(zip(times, values)):
            if not _finite(t) or not _finite(v) or v < lo or v > hi:
                raise ValueError(f"{label} entry {idx} out of bounds")
            if idx > 0 and t - times[idx - 1] < min_step:
                raise ValueError(f"{label} time step {idx} violates minimum duration")
        return float(times[-1])

    dur_rabi = check_grid(rabi_times, rabi_values, 0.0, limits["max_rabi_rad_us"], "rabi")
    dur_det = check_grid(detuning_times, detuning_values, limits["min_detuning_rad_us"], limits["max_detuning_rad_us"], "detuning")
    if abs(dur_rabi - dur_det) > 1e-12:
        raise ValueError("Rabi and detuning waveforms must share total duration")
    return {
        "atom_count": len(atoms),
        "duration_us": dur_rabi,
        "shots": shots,
        "execution_performed": False,
    }


def validate_ibm_timing_schedule(dt_ns, instructions, alignment=16):
    """Validate sample-accurate dynamic circuit / pulse timing schedules."""
    if not _finite(dt_ns) or dt_ns <= 0:
        raise ValueError("Positive finite dt_ns required")
    if type(alignment) is not int or alignment <= 0:
        raise ValueError("Positive integer alignment required")
    if type(instructions) is not list or not instructions:
        raise ValueError("Timing schedule requires at least one instruction")
    channel_end = {}
    max_end = 0
    for idx, instr in enumerate(instructions):
        if type(instr) is not dict:
            raise ValueError(f"Instruction {idx} malformed")
        kind = instr.get("kind")
        channel = instr.get("channel")
        start = instr.get("start_sample")
        dur = instr.get("duration_samples")
        if kind not in ("play", "delay", "acquire") or type(channel) is not str or not channel:
            raise ValueError(f"Instruction {idx} malformed")
        if type(start) is not int or start < 0 or type(dur) is not int or dur <= 0:
            raise ValueError(f"Instruction {idx} sample timing invalid")
        if start % alignment != 0 or dur % alignment != 0:
            raise ValueError(f"Instruction {idx} violates alignment multiple {alignment}")
        if start < channel_end.get(channel, 0):
            raise ValueError(f"Channel {channel} overlap at sample {start}")
        channel_end[channel] = start + dur
        max_end = max(max_end, start + dur)
    return {
        "dt_ns": float(dt_ns),
        "alignment": alignment,
        "total_samples": max_end,
        "total_duration_ns": max_end * float(dt_ns),
        "channels": tuple(sorted(channel_end)),
        "execution_performed": False,
    }


def unsupported_live_workflow(workflow):
    return {
        "workflow": str(workflow),
        "supported_locally": False,
        "reason": "Live cloud credentials, remote calibration data, and QPU/simulator execution remain external.",
    }

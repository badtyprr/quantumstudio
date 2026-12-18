"""Explicit finite QIR import (static base profile + bounded adaptive branches)."""
import argparse
import hashlib
import json
import math
import re
from pathlib import Path

import pyqir

MAX_BYTES = 1024 * 1024
MAX_INSTRUCTIONS = 4096
MAX_BLOCKS = 32
MAX_NESTING = 8
# Matches the existing native exact-circuit wire limit; sampled execution can
# support more, but this wire bound fits either engine. Other budgets still apply.
MAX_QUBITS = 10
GATES = {
    "h__body": ("h", 1), "x__body": ("x", 1), "y__body": ("y", 1), "z__body": ("z", 1),
    "s__body": ("s", 1), "s__adj": ("sdg", 1), "sdg__body": ("sdg", 1),
    "t__body": ("t", 1), "t__adj": ("tdg", 1), "tdg__body": ("tdg", 1),
    "sx__body": ("sx", 1), "sx__adj": ("sxdg", 1), "sxdg__body": ("sxdg", 1),
    "cnot__body": ("cx", 2), "cx__body": ("cx", 2), "cz__body": ("cz", 2),
    "cy__body": ("cy", 2), "ch__body": ("ch", 2), "swap__body": ("swap", 2),
    "ccx__body": ("ccx", 3), "ccz__body": ("ctrl(2) @ z", 3), "cswap__body": ("cswap", 3),
}
PARAM_GATES = {
    "rx__body": ("rx", 1, 1), "ry__body": ("ry", 1, 1), "rz__body": ("rz", 1, 1),
    "p__body": ("p", 1, 1), "phase__body": ("p", 1, 1), "u1__body": ("p", 1, 1),
    "u3__body": ("U", 3, 1),
    "cp__body": ("cp", 1, 2), "crx__body": ("crx", 1, 2), "cry__body": ("cry", 1, 2), "crz__body": ("crz", 1, 2),
    "rxx__body": ("rxx", 1, 2), "ryy__body": ("ryy", 1, 2), "rzz__body": ("rzz", 1, 2),
}


def terminal_output_targets(statements):
    """Alias only a bijection of terminal measurements and final records.

    Interleaved records, overwritten result slots, adaptive branches and resets
    after measurement need explicit classical storage.
    """
    phase = 'gates'
    measured, recorded = [], []
    for statement in statements:
        if isinstance(statement, str):
            if phase != 'gates':
                return None
        elif statement[0] == 'if':
            return None
        elif statement[0] == 'measure':
            if phase == 'outputs':
                return None
            phase = 'measurements'
            measured.append(statement[2])
        else:
            phase = 'outputs'
            recorded.append(statement[2])
    if (not recorded or len(measured) != len(set(measured))
            or len(recorded) != len(set(recorded)) or set(measured) != set(recorded)):
        return None
    return {result: len(recorded)-1-ordinal for ordinal, result in enumerate(recorded)}


def cudaq_resources(module, entry):
    flags = ("qir_major_version", "qir_minor_version", "dynamic_qubit_management", "dynamic_result_management")
    attrs = {a.string_kind: a.string_value for a in entry.attributes.func}
    if (any(module.get_flag(key) is not None for key in flags)
            or not entry.name.startswith("__nvqpp__mlirgen__")
            or attrs.get("qir_profiles") != "base_profile" or attrs.get("output_labeling_schema") != "schema_id"):
        raise ValueError("CUDAQ_BASE_PROFILE")
    # CUDA-Q may retain a specialized argument in the ABI. Every accepted
    # instruction below requires its operands to be static constants.
    for param in entry.params:
        if not (param.type.is_double or isinstance(param.type, pyqir.IntType) and param.type.width == 64):
            raise ValueError("QIR_ENTRY_POINT_SHAPE")
    modern = "required_num_qubits" in attrs
    qubits, results = ("required_num_qubits", "required_num_results") if modern else ("requiredQubits", "requiredResults")
    other = ("requiredQubits", "requiredResults") if modern else ("required_num_qubits", "required_num_results")
    if any(key in attrs for key in other):
        raise ValueError("CUDAQ_RESOURCE_DECLARATION")
    counts = [attrs.get(qubits, ""), attrs.get(results, "0")]
    if not all(re.fullmatch(r"[0-9]{1,3}", count) for count in counts):
        raise ValueError("CUDAQ_RESOURCE_DECLARATION")
    return int(counts[0]), int(counts[1]), attrs.get("output_names")


def cudaq_label(value):
    if not isinstance(value, pyqir.GlobalVariable) or not value.is_constant:
        raise ValueError("CUDAQ_OUTPUT_LABEL")
    raw = pyqir.extract_byte_string(value)
    if not raw or not raw.endswith(b"\0") or b"\0" in raw[:-1]:
        raise ValueError("CUDAQ_OUTPUT_LABEL")
    return raw[:-1].decode("utf-8")


def _flatten_adaptive_count(statements):
    count = 0
    for stmt in statements:
        if isinstance(stmt, tuple) and stmt[0] == "if":
            count += _flatten_adaptive_count(stmt[3]) + _flatten_adaptive_count(stmt[4])
        elif isinstance(stmt, tuple) and stmt[0] == "output":
            count += 1
    return count


def import_qir(raw, *, bitcode=False, cudaq_base=False, adaptive=False):
    """Translate a static or bounded adaptive QIR entry point to OpenQASM 3.

    Preserve measurement writes and output snapshots in instruction order.
    Unsupported features reject the entire input before any output is written.
    """
    if type(raw) is not bytes or not raw or len(raw) > MAX_BYTES:
        raise ValueError("QIR_INPUT_SIZE")
    if cudaq_base and adaptive:
        raise ValueError("QIR_UNSUPPORTED_PROFILE")
    context = pyqir.Context()
    try:
        module = (pyqir.Module.from_bitcode(context, raw) if bitcode
                  else pyqir.Module.from_ir(context, raw.decode("utf-8")))
    except Exception as error:
        raise ValueError("QIR_PARSE_FAILED") from error
    if module.verify() is not None:
        raise ValueError("QIR_INVALID_LLVM")
    version = (pyqir.qir_major_version(module), pyqir.qir_minor_version(module))
    if not cudaq_base and (version not in {(1, 0), (1, 1), (2, 0)}
            or pyqir.dynamic_qubit_management(module) is not False
            or pyqir.dynamic_result_management(module) is not False):
        raise ValueError("QIR_UNSUPPORTED_PROFILE")
    entries = [f for f in module.functions if pyqir.is_entry_point(f)]
    if len(entries) != 1:
        raise ValueError("QIR_ENTRY_POINT_COUNT")
    entry = entries[0]
    blocks = list(entry.basic_blocks)
    if (entry.params and not cudaq_base) or not entry.type.ret.is_void or not blocks:
        raise ValueError("QIR_ENTRY_POINT_SHAPE")
    if not adaptive and len(blocks) != 1:
        raise ValueError("QIR_ENTRY_POINT_SHAPE")
    if adaptive and len(blocks) > MAX_BLOCKS:
        raise ValueError("QIR_ADAPTIVE_BLOCK_LIMIT")
    if cudaq_base:
        qubits, results, output_names = cudaq_resources(module, entry)
    else:
        qubits = pyqir.required_num_qubits(entry)
        results = pyqir.required_num_results(entry)
    array_size = None
    record_layout = []
    measurement_wires = {}
    output_containers = []
    if type(qubits) is not int or not 1 <= qubits <= MAX_QUBITS:
        raise ValueError("QIR_QUBIT_LIMIT")
    if type(results) is not int or not 0 <= results <= 64:
        raise ValueError("QIR_RESULT_LIMIT")
    total_instructions = sum(len(bb.instructions) for bb in blocks)
    if total_instructions > MAX_INSTRUCTIONS:
        raise ValueError("QIR_INSTRUCTION_LIMIT")
    for bb in blocks:
        insns = bb.instructions
        if not insns or insns[-1].opcode not in (pyqir.Opcode.RET, pyqir.Opcode.BR):
            raise ValueError("QIR_TERMINATOR")
        if not adaptive and insns[-1].opcode != pyqir.Opcode.RET:
            raise ValueError("QIR_TERMINATOR")

    # Verify acyclicity across reachable blocks and establish topological order.
    block_map = {bb.name: bb for bb in blocks}
    if len(block_map) != len(blocks):
        raise ValueError("QIR_ADAPTIVE_CFG")
    topo = []
    color = {}

    def dfs_topo(name):
        state = color.get(name, 0)
        if state == 1:
            raise ValueError("QIR_ADAPTIVE_LOOP")
        if state == 2:
            return
        color[name] = 1
        term = block_map[name].instructions[-1]
        for succ in getattr(term, "successors", ()):
            if succ.name not in block_map:
                raise ValueError("QIR_ADAPTIVE_CFG")
            dfs_topo(succ.name)
        color[name] = 2
        topo.append(name)

    dfs_topo(blocks[0].name)
    topo_order = {name: idx for idx, name in enumerate(reversed(topo))}

    def reachable_before(start_name, stop_name):
        seen = set()
        queue = [start_name]
        while queue:
            cur = queue.pop(0)
            if cur == stop_name or cur in seen:
                continue
            seen.add(cur)
            for succ in getattr(block_map[cur].instructions[-1], "successors", ()):
                queue.append(succ.name)
        return seen

    state = {
        "outputs": 0,
        "initialized": False,
        "used_adaptive": len(blocks) > 1,
        "saw_reset_after_measure": False,
        "saw_any_measure": False,
        "ssa_conds": {},
    }

    def static_id(value, bound, label):
        if not isinstance(value.type, pyqir.PointerType):
            raise ValueError("QIR_POINTER_TYPE:" + label)
        number = pyqir.ptr_id(value)
        if type(number) is not int or not 0 <= number < bound:
            raise ValueError("QIR_STATIC_ID:" + label)
        return number

    def process_call(instruction, ordinal, is_entry_first, measured, stmts):
        callee = instruction.callee
        if (not isinstance(callee, pyqir.Function) or callee.basic_blocks
                or re.search(r"^declare [^\n]*?@__quantum__\w+\([^\n\"]*?\.\.\.\)", str(callee), re.MULTILINE)):
            raise ValueError("QIR_UNSUPPORTED_CALLEE:" + str(ordinal))
        name = callee.name
        args = instruction.args
        is_void = callee.type.ret.is_void
        if adaptive and name == "__quantum__qis__read_result__body":
            if not (isinstance(callee.type.ret, pyqir.IntType) and callee.type.ret.width == 1):
                raise ValueError("QIR_CALL_SIGNATURE:" + name)
            if len(args) != 1 or len(callee.params) != 1:
                raise ValueError("QIR_CALL_SIGNATURE:" + name)
            result = static_id(args[0], results, "result")
            if result not in measured:
                raise ValueError("QIR_UNMEASURED_READ:" + str(result))
            state["used_adaptive"] = True
            state["ssa_conds"][str(instruction)] = (result, 1)
            return
        if not is_void:
            raise ValueError("QIR_UNSUPPORTED_CALLEE:" + str(ordinal))
        if len(args) != len(callee.params):
            raise ValueError("QIR_CALL_SIGNATURE:" + name)
        if array_size is not None and name != "__quantum__rt__result_record_output":
            raise ValueError("CUDAQ_OUTPUT_ARRAY")
        if name == "__quantum__rt__array_record_output" and cudaq_base:
            if (len(args) != 2 or not isinstance(callee.params[0].type, pyqir.IntType)
                    or callee.params[0].type.width != 64 or not isinstance(callee.params[1].type, pyqir.PointerType)
                    or not isinstance(args[0], pyqir.IntConstant) or args[0].type.width != 64
                    or not 1 <= args[0].value <= 64 or cudaq_label(args[1]) != f"array<i1 x {args[0].value}>"):
                raise ValueError("CUDAQ_OUTPUT_ARRAY")
            nonlocal_arr = args[0].value
            return nonlocal_arr
        if name in ("__quantum__rt__array_record_output", "__quantum__rt__tuple_record_output") and not cudaq_base:
            if (len(args) != 2 or not isinstance(callee.params[0].type, pyqir.IntType)
                    or callee.params[0].type.width != 64 or not isinstance(callee.params[1].type, pyqir.PointerType)
                    or not isinstance(args[0], pyqir.IntConstant) or args[0].type.width != 64
                    or not 1 <= args[0].value <= 64 or pyqir.ptr_id(args[1]) != 0):
                raise ValueError("QIR_OUTPUT_SIGNATURE")
            kind = "array" if "array" in name else "tuple"
            output_containers.append({"kind": kind, "size": args[0].value})
            return None
        if name.startswith("__quantum__qis__") and name[len("__quantum__qis__"):] in PARAM_GATES:
            gate, nparams, nqubits = PARAM_GATES[name[len("__quantum__qis__"):]]
            if len(args) != nparams + nqubits:
                raise ValueError("QIR_ROTATION_SIGNATURE:" + name)
            angles = []
            for p_idx in range(nparams):
                if (not callee.params[p_idx].type.is_double or not isinstance(args[p_idx], pyqir.FloatConstant)
                        or not args[p_idx].type.is_double):
                    raise ValueError("QIR_ROTATION_SIGNATURE:" + name)
                val = args[p_idx].value
                if not math.isfinite(val):
                    raise ValueError("QIR_NONFINITE_ROTATION")
                angles.append(val)
            for q_idx in range(nparams, nparams + nqubits):
                if not isinstance(callee.params[q_idx].type, pyqir.PointerType):
                    raise ValueError("QIR_ROTATION_SIGNATURE:" + name)
            targets = [static_id(args[q_idx], qubits, "qubit") for q_idx in range(nparams, nparams + nqubits)]
            if len(set(targets)) != nqubits:
                raise ValueError("QIR_GATE_TARGET_ALIAS")
            arg_str = ", ".join(repr(a) for a in angles)
            wire_str = ", ".join(f"q[{q}]" for q in targets)
            stmts.append(f"{gate}({arg_str}) {wire_str};")
            return None
        if any(not isinstance(a.type, pyqir.PointerType) for a in (*args, *callee.params)):
            raise ValueError("QIR_CALL_SIGNATURE:" + name)
        if name == "__quantum__rt__initialize":
            if state["initialized"] or not is_entry_first or len(args) != 1 or pyqir.ptr_id(args[0]) != 0:
                raise ValueError("QIR_INITIALIZE")
            state["initialized"] = True
        elif name == "__quantum__rt__result_record_output":
            if len(args) != 2 or (not cudaq_base and pyqir.ptr_id(args[1]) != 0):
                raise ValueError("QIR_OUTPUT_SIGNATURE")
            result = static_id(args[0], results, "result")
            if result not in measured:
                raise ValueError("QIR_UNMEASURED_OUTPUT:" + str(result))
            if state["outputs"] >= 64:
                raise ValueError("QIR_OUTPUT_LIMIT")
            if cudaq_base:
                if array_size is None or state["outputs"] >= array_size:
                    raise ValueError("CUDAQ_OUTPUT_ARRAY")
                record_layout.append([result, [measurement_wires[result], cudaq_label(args[1])]])
            stmts.append(("output", state["outputs"], result))
            state["outputs"] += 1
        elif name == "__quantum__qis__mz__body":
            if len(args) != 2:
                raise ValueError("QIR_MEASUREMENT_SIGNATURE")
            qubit = static_id(args[0], qubits, "qubit")
            result = static_id(args[1], results, "result")
            stmts.append(("measure", qubit, result))
            measured.add(result)
            state["saw_any_measure"] = True
            measurement_wires[result] = qubit
        elif name == "__quantum__qis__reset__body":
            if len(args) != 1:
                raise ValueError("QIR_RESET_SIGNATURE")
            qubit = static_id(args[0], qubits, "qubit")
            if state["saw_any_measure"]:
                state["saw_reset_after_measure"] = True
            stmts.append(f"reset q[{qubit}];")
        elif name.startswith("__quantum__qis__") and name[len("__quantum__qis__"):] in GATES:
            gate, arity = GATES[name[len("__quantum__qis__"):]]
            if len(args) != arity:
                raise ValueError("QIR_GATE_ARITY:" + name)
            targets = [static_id(a, qubits, "qubit") for a in args]
            if len(set(targets)) != arity:
                raise ValueError("QIR_GATE_TARGET_ALIAS")
            stmts.append(gate + " " + ", ".join(f"q[{q}]" for q in targets) + ";")
        else:
            raise ValueError("QIR_UNSUPPORTED_CALL:" + name)
        return None

    def process_icmp(instruction):
        if not adaptive or len(instruction.operands) != 2:
            raise ValueError("QIR_UNSUPPORTED_INSTRUCTION:icmp")
        a, b = instruction.operands
        if str(a) in state["ssa_conds"] and isinstance(b, pyqir.IntConstant):
            slot, want = state["ssa_conds"][str(a)]
            const = b
        elif str(b) in state["ssa_conds"] and isinstance(a, pyqir.IntConstant):
            slot, want = state["ssa_conds"][str(b)]
            const = a
        else:
            raise ValueError("QIR_UNSUPPORTED_ICMP")
        if not isinstance(const.type, pyqir.IntType) or const.type.width != 1:
            raise ValueError("QIR_UNSUPPORTED_ICMP")
        pred = instruction.predicate
        if pred not in (pyqir.IntPredicate.EQ, pyqir.IntPredicate.NE):
            raise ValueError("QIR_UNSUPPORTED_ICMP")
        same = (want == int(const.value))
        if pred == pyqir.IntPredicate.EQ:
            state["ssa_conds"][str(instruction)] = (slot, 1 if same else 0)
        else:
            state["ssa_conds"][str(instruction)] = (slot, 0 if same else 1)

    def walk_region(start_name, stop_name, measured_in, active, depth):
        nonlocal array_size
        stmts = []
        measured = set(measured_in)
        cur_name = start_name
        while cur_name != stop_name:
            if cur_name in active:
                raise ValueError("QIR_ADAPTIVE_LOOP")
            active = active | {cur_name}
            bb = block_map[cur_name]
            insns = bb.instructions
            for idx, ins in enumerate(insns[:-1]):
                if isinstance(ins, pyqir.Call):
                    res = process_call(ins, idx, (cur_name == blocks[0].name and idx == 0), measured, stmts)
                    if res is not None:
                        array_size = res
                elif adaptive and isinstance(ins, pyqir.ICmp):
                    process_icmp(ins)
                else:
                    raise ValueError("QIR_UNSUPPORTED_INSTRUCTION:" + str(idx))
            term = insns[-1]
            if term.opcode == pyqir.Opcode.RET:
                if stop_name is not None or depth > 0:
                    raise ValueError("QIR_ADAPTIVE_CFG")
                return stmts, measured
            if term.opcode != pyqir.Opcode.BR or not adaptive:
                raise ValueError("QIR_TERMINATOR")
            succs = list(term.successors)
            if len(succs) == 1:
                cur_name = succs[0].name
                continue
            if len(succs) != 2:
                raise ValueError("QIR_ADAPTIVE_CFG")
            if depth >= MAX_NESTING:
                raise ValueError("QIR_ADAPTIVE_DEPTH")
            cond_key = str(term.operands[0])
            if cond_key not in state["ssa_conds"]:
                raise ValueError("QIR_UNSUPPORTED_BRANCH")
            cond_slot, cond_bit = state["ssa_conds"][cond_key]
            # Note: in PyQIR br i1, successors[0] is falseDest (else) and successors[1] is trueDest (then).
            else_name, then_name = succs[0].name, succs[1].name
            r_then = reachable_before(then_name, stop_name)
            r_else = reachable_before(else_name, stop_name)
            common = r_then & r_else
            if not common:
                merge_name = stop_name
                if merge_name is None:
                    raise ValueError("QIR_ADAPTIVE_CFG")
            else:
                merge_name = min(common, key=lambda n: topo_order[n])
            then_stmts, m_then = walk_region(then_name, merge_name, measured, active, depth + 1)
            else_stmts, m_else = walk_region(else_name, merge_name, measured, active, depth + 1)
            measured = m_then & m_else
            stmts.append(("if", cond_slot, cond_bit, then_stmts, else_stmts))
            cur_name = merge_name
        return stmts, measured

    statements, _ = walk_region(blocks[0].name, None, set(), set(), 0)
    outputs = state["outputs"]
    if cudaq_base:
        if array_size != (outputs or None):
            raise ValueError("CUDAQ_OUTPUT_ARRAY")
        expected = [record_layout] if outputs else None
        if json.dumps(json.loads(output_names) if output_names is not None else None) != json.dumps(expected):
            raise ValueError("CUDAQ_OUTPUT_NAMES")
    targets = None if (state["used_adaptive"] or state["saw_reset_after_measure"]) else terminal_output_targets(statements)
    if targets is None and outputs and results + outputs > 64:
        raise ValueError("QIR_CLASSICAL_STORAGE_LIMIT")
    if state["used_adaptive"] and results + outputs > 64:
        raise ValueError("QIR_CLASSICAL_STORAGE_LIMIT")
    lines = ['OPENQASM 3.0;', 'include "stdgates.inc";', f'qubit[{qubits}] q;']
    need_result_storage = state["used_adaptive"] or (targets is None and outputs)
    if need_result_storage and results:
        lines.append(f"bit[{results}] result;")
    if outputs:
        lines.append(f"output bit[{outputs}] out;")

    def emit(stmt_list, indent=""):
        for statement in stmt_list:
            if isinstance(statement, str):
                lines.append(indent + statement)
            elif statement[0] == "measure":
                _, qubit, result = statement
                if targets is not None:
                    prefix = f"out[{targets[result]}] = "
                elif state["used_adaptive"] or outputs:
                    prefix = f"result[{result}] = "
                else:
                    prefix = ""
                lines.append(indent + prefix + f"measure q[{qubit}];")
            elif statement[0] == "output":
                _, ordinal, result = statement
                # OpenQASM bitstrings display highest index first; QIR records
                # appear chronologically. Snapshot each record at its call site.
                if targets is None:
                    lines.append(indent + f"out[{outputs - 1 - ordinal}] = result[{result}];")
            elif statement[0] == "if":
                _, slot, bit_val, then_stmts, else_stmts = statement
                lines.append(indent + f"if (result[{slot}] == {bit_val}) {{")
                emit(then_stmts, indent + "  ")
                if else_stmts:
                    lines.append(indent + "} else {")
                    emit(else_stmts, indent + "  ")
                lines.append(indent + "}")

    emit(statements)
    qasm = "\n".join(lines) + "\n"
    lowering = (
        "adaptive-branches" if state["used_adaptive"]
        else "terminal-measurement-aliases" if targets is not None
        else "record-snapshots"
    )
    report = dict(route="qir-to-openqasm3", source_sha256=hashlib.sha256(raw).hexdigest(),
                source_format="bitcode" if bitcode else "llvm-ir", entry_point=entry.name,
                qubits=qubits, result_slots=results, output_slots=outputs,
                output_order="QIR record order, leftmost bit first",
                output_lowering=lowering,
                openqasm=qasm, execution_performed=False)
    if output_containers:
        report["output_containers"] = output_containers
    if cudaq_base:
        report.update(input_profile="cudaq-base", output_array_size=array_size, output_records=record_layout)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--cudaq-base", action="store_true", help="Read unversioned CUDA-Q base-profile compiler exports")
    parser.add_argument("--adaptive", action="store_true", help="Enable bounded acyclic QIR adaptive branching")
    parser.add_argument("--bitcode", action="store_true")
    parser.add_argument("--output", type=Path, help="New OpenQASM file; existing files are refused")
    args = parser.parse_args()
    with args.source.open("rb") as stream:
        raw = stream.read(MAX_BYTES + 1)
    result = import_qir(raw, bitcode=args.bitcode, cudaq_base=args.cudaq_base, adaptive=args.adaptive)
    if args.output:
        with args.output.open("xb") as stream:
            stream.write(result["openqasm"].encode("utf-8"))
    print(json.dumps(result))


if __name__ == "__main__":
    main()

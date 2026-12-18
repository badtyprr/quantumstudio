"""Compile OpenQASM 2/3 to the editor's validated circuit format.

Uses qBraid PyQASM 1.0.4. The adapter fails closed for AST operations that
cannot be represented by CircuitComposer; it never executes Python input.
"""
import json
import math
import sys
import copy
import struct
from dataclasses import fields, is_dataclass

import openqasm3.ast as ast
import pyqasm
from pyqasm.visitor import QasmVisitor
from pyqasm.expressions import Qasm3ExprEvaluator
from pyqasm.transformer import Qasm3Transformer
from pyqasm.validator import Qasm3Validator
from pyqasm.elements import Context
from qasm_source_diagnostics import error_at, copy_span, diagnostic_context
from qasm_subroutine_scope import prepare_subroutine_scope
from qasm_concat_parser import concatenation_program
from qasm_runtime_subroutines import lower_runtime_subroutines
from qasm_runtime_wires import RuntimeWires, WireReferenceCheck, QuantumSelectorTypeCheck
from qasm_runtime_arrays import ArrayCopyStatement, ArrayReferenceCheck, map_view, view_document, lower_arrays, selection as array_selection, declarations as array_declarations

from qasm_runtime_numeric import NUMERIC_TYPES, FUNCTIONS as NUMERIC_FUNCTIONS, contains_numeric, lower_numeric

RUNTIME_SCALAR_TYPES=(ast.IntType,ast.UintType,ast.BoolType)+NUMERIC_TYPES


def unroll_preserving_phase(module, primitives, preserve_branches=False):
    """Adapt the pinned compiler's controlled-gphase lowering.

    PyQASM 1.0.4 lowers controlled gphase through its basic P decomposition,
    yielding Rz and losing a global phase. Emit a numeric P/CP node with the actual controls, preserving its phase.
    The helper is a single-request process; restore the method for test callers.
    """
    if pyqasm.__version__ != '1.0.4':
        raise ValueError('This compiler adapter requires PyQASM 1.0.4.')
    original = QasmVisitor._visit_phase_operation
    original_range = Qasm3Transformer.get_qubits_from_range_definition
    original_switch = QasmVisitor._visit_switch_statement
    original_branch = QasmVisitor._visit_branching_statement
    original_visit_map = QasmVisitor._construct_visit_map
    original_break = QasmVisitor._visit_break
    original_continue = QasmVisitor._visit_continue
    original_for = QasmVisitor._visit_forin_loop
    original_while = QasmVisitor._visit_while_loop
    original_assignment = QasmVisitor._visit_classical_assignment
    original_declaration = QasmVisitor._visit_classical_declaration
    original_function = QasmVisitor._visit_function_call
    original_gate = QasmVisitor._visit_generic_gate_operation
    original_measurement = QasmVisitor._visit_measurement
    original_reset = QasmVisitor._visit_reset
    runtime_integer_names={node.identifier.name for node in nodes(module.original_program,True)
                           if isinstance(node,ast.ClassicalDeclaration) and isinstance(node.type,RUNTIME_SCALAR_TYPES)}
    def in_function(visitor):
        # PyQASM pushes one mapping per activation, including {} for a call
        # with no quantum arguments. Nested block scopes retain this stack.
        return bool(visitor._function_qreg_size_map)
    def function_call(visitor, statement):
        depth=getattr(visitor,'_quantum_call_depth',0)
        calls=getattr(visitor,'_quantum_call_count',0)+1
        if depth>=32:raise error_at(statement,'Subroutine call nesting exceeds 32 levels.')
        if calls>4096:raise error_at(statement,'Subroutine expansion exceeds 4096 calls.')
        visitor._quantum_call_depth=depth+1;visitor._quantum_call_count=calls
        try:return original_function(visitor,statement)
        finally:visitor._quantum_call_depth=depth
    def require_range_integer(value,origin):
        if (isinstance(value,ast.BooleanLiteral) or isinstance(value,ast.Cast) and isinstance(value.type,ast.BoolType) or
            isinstance(value,ast.UnaryExpression) and value.op.name=='!' or
            isinstance(value,ast.BinaryExpression) and value.op.name in ('==','!=','<','<=','>','>=','&&','||')):
            raise error_at(origin,'For-loop range bounds and step require integers; cast Boolean values explicitly.')
    def for_loop(visitor, statement):
        bounds=statement.set_declaration
        if getattr(statement,'_quantum_runtime_for',False):
            for item in nodes(statement):
                if isinstance(item,(ast.QubitDeclaration,ast.QuantumGateDefinition,ast.SubroutineDefinition)):
                    raise error_at(item,'Global declarations are not allowed in runtime loops.')
            with diagnostic_context(statement):
                captured=ast.RangeDefinition(start=normalize(visitor,bounds.start,typed=True),
                                            end=normalize(visitor,bounds.end,typed=True),
                                            step=normalize(visitor,bounds.step or ast.IntegerLiteral(1),typed=True))
            for value in (captured.start,captured.end,captured.step):require_range_integer(value,statement)
            proxy=copy_span(ast.BranchingStatement(condition=ast.BooleanLiteral(True),if_block=statement.block,else_block=[]),statement)
            compiled=branch(visitor,proxy,force=True)
            return [copy_span(ast.ForInLoop(type=statement.type,identifier=statement.identifier,set_declaration=captured,block=item.if_block),statement) for item in compiled]
        if not isinstance(bounds,ast.RangeDefinition):
            return original_for(visitor,statement)
        start=Qasm3ExprEvaluator.evaluate_expression(bounds.start)[0]
        stop=Qasm3ExprEvaluator.evaluate_expression(bounds.end)[0]
        step=1 if bounds.step is None else Qasm3ExprEvaluator.evaluate_expression(bounds.step)[0]
        if any(type(value) is not int for value in (start,stop,step)):
            raise error_at(statement,'For-loop range bounds and step must be integers.')
        if step==0:raise error_at(statement,'For-loop range step must not be zero.')
        distance=(stop-start) if step>0 else (start-stop)
        count=0 if distance<0 else distance//abs(step)+1
        if count>visitor._loop_limit:
            raise error_at(statement,'For-loop range exceeds the compiler iteration limit.')
        # The pinned compiler uses range(start, end + step, step). Align end to
        # the last included value so a non-divisible range cannot overshoot.
        # A copied node also keeps caller ASTs intact when compilation fails.
        corrected=copy.copy(statement)
        corrected.set_declaration=copy.copy(bounds)
        corrected.set_declaration.end=ast.IntegerLiteral(start+(count-1)*step)
        return original_for(visitor,corrected)
    def integers(visitor):
        return getattr(visitor, '_quantum_integer_names', set())
    def runtime(visitor,value):
        return any(hasattr(item,"_quantum_array") or isinstance(item,ast.Identifier) and (item.name in visitor._global_creg_size_map or item.name in integers(visitor) or item.name in getattr(visitor,'_quantum_numeric_names',{})) for item in nodes(value))
    def real_angle(visitor,value,depth=0):
        if depth>=32:raise ValueError('Runtime angles exceed 32 levels.')
        if any(isinstance(item,ast.Identifier) and item.name in getattr(visitor,'_quantum_numeric_names',{}) or isinstance(item,ast.FunctionCall) and item.name.name in NUMERIC_FUNCTIONS or isinstance(item,ast.Cast) and (isinstance(item.type,ast.AngleType) or isinstance(item.type,ast.FloatType) and item.type.size is not None and Qasm3ExprEvaluator.evaluate_expression(item.type.size)[0]!=64) for item in nodes(value)):
            return {'Kind':'Numeric','Value':normalize_numeric(visitor,value,depth)}
        def integer():return {'Kind':'Integer','IntegerValue':normalize(visitor,value,typed=True)}
        if not runtime(visitor,value):
            result=Qasm3ExprEvaluator.evaluate_expression(value)[0]
            if type(result) is int:return integer()
            if type(result) is not float or not math.isfinite(result):raise ValueError('Runtime angles require finite real values.')
            return {'Kind':'Constant','ValueBits':str(struct.unpack('>Q',struct.pack('>d',result))[0])}
        if isinstance(value,ast.Cast) and isinstance(value.type,ast.FloatType):
            if value.type.size is not None and Qasm3ExprEvaluator.evaluate_expression(value.type.size)[0]!=64:
                raise ValueError('Runtime real casts currently require float[64].')
            result=real_angle(visitor,value.argument,depth+1)
            result['_quantum_float']=True
            return result
        if isinstance(value,ast.BinaryExpression) and value.op.name in ('+','-','*','/'):
            left=real_angle(visitor,value.lhs,depth+1);right=real_angle(visitor,value.rhs,depth+1)
            if left['Kind']=='Integer' and right['Kind']=='Integer' and not left.get('_quantum_float') and not right.get('_quantum_float'):return integer()
            return {'Kind':'Binary','Operator':{'+':'Add','-':'Subtract','*':'Multiply','/':'Divide'}[value.op.name],'Left':left,'Right':right}
        if isinstance(value,ast.UnaryExpression) and value.op.name=='-':
            operand=real_angle(visitor,value.expression,depth+1)
            if operand['Kind']=='Integer' and not operand.get('_quantum_float'):return integer()
            return {'Kind':'Binary','Operator':'Multiply','Left':{'Kind':'Constant','ValueBits':'13830554455654793216'},'Right':operand}
        return integer()
    def source_gate(visitor,operation,ctrls=None):
        try:
            result=original_gate(visitor,operation,ctrls)
        except ArithmeticError as error:
            raise error_at(operation,str(error)) from error
        for item in result:
            if getattr(item,'span',None) is None:
                copy_span(item,operation)
        return result
    def gate(visitor,operation,ctrls=None):
        phase_gate=isinstance(operation,ast.QuantumPhase)
        arguments=[operation.argument] if phase_gate else operation.arguments
        if not runtime(visitor,arguments) and not runtime(visitor,operation.modifiers):
            return source_gate(visitor,operation,ctrls)
        name='gphase' if phase_gate else operation.name.name
        kinds={'rx':'X','ry':'Y','rz':'Z','p':'Phase','phase':'Phase','u1':'Phase','gphase':'GlobalPhase',
               'u':'U3','U':'U3','u3':'U3','cp':'Phase','crx':'X','cry':'Y','crz':'Z'}
        if name not in kinds or name in visitor._custom_gates or ctrls or in_function(visitor):
            raise error_at(operation,'Runtime parameters require a supported primitive gate outside subroutines.')
        if len(arguments)!=(3 if kinds[name]=='U3' else 1):
            raise error_at(operation,'Incorrect number of runtime gate parameters.')
        if getattr(operation,'duration',None) is not None:raise error_at(operation,'Timed gates are not supported.')
        try:
            parameters=[real_angle(visitor,value) for value in arguments]
            controls=[];power=ast.IntegerLiteral(1)
            for modifier in operation.modifiers:
                kind=modifier.modifier.name
                if kind in ('ctrl','negctrl'):
                    if runtime(visitor,modifier.argument):raise ValueError('Control counts must be compile-time constants.')
                    count=1 if modifier.argument is None else Qasm3ExprEvaluator.evaluate_expression(modifier.argument)[0]
                    if type(count) is not int or not 1<=count<=3:raise ValueError('Control counts must be 1–3.')
                    controls.extend([kind=='ctrl']*count)
                elif kind in ('inv','pow'):
                    factor=ast.IntegerLiteral(-1) if kind=='inv' else normalize(visitor,modifier.argument,typed=True)
                    power=ast.BinaryExpression(op=ast.BinaryOperator['*'],lhs=power,rhs=factor)
                else:raise ValueError('Unsupported runtime gate modifier.')
            if name in ('cp','crx','cry','crz'):controls.append(True)
            count=len(controls)+(0 if phase_gate else 1)
            if count>3:raise ValueError('Runtime gates support at most three wires.')
            operands=operation.qubits or []
            if len(operands)!=count:raise ValueError('Incorrect number of runtime gate operands.')
            groups=[]
            for operand in operands:
                proxy=ast.QuantumGate(modifiers=[],name=ast.Identifier('id'),arguments=[],qubits=[operand])
                groups.append(visitor._get_op_bits(proxy,qubits=True))
            size=max([len(group) for group in groups] or [1])
            if any(len(group) not in (1,size) for group in groups):raise ValueError('Broadcast register sizes must agree.')
            state=0
            for positive in controls:state=(state<<1)|int(positive)
            expanded=[]
            for index in range(size):
                targets=[group[0 if len(group)==1 else index] for group in groups]
                keys=[(target.name.name,target.indices[0][0].value) for target in targets]
                if len(set(keys))!=len(keys):raise ValueError('Runtime gate wires must be distinct.')
                item=ast.QuantumGate(modifiers=[],name=ast.Identifier(name),arguments=[],qubits=targets)
                item.span=copy.deepcopy(operation.span)
                # Keep the established version-11 representation for simple rotations.
                if name in ('rx','ry','rz') and not operation.modifiers:
                    item._quantum_runtime_angle=copy.deepcopy(parameters[0])
                else:
                    item._quantum_runtime_gate={'Gate':kinds[name],'Controls':len(controls),'ControlState':str(state),
                                                'Parameters':copy.deepcopy(parameters),'Power':copy.deepcopy(power),'PublishedU':name=='U'}
                expanded.append(item)
        except ValueError as error:
            raise error_at(operation,str(error)) from error
        return expanded
    wire_adapter=RuntimeWires(runtime,lambda visitor,value,typed=False: normalize(visitor,value,typed=typed))
    def indexed_gate(visitor,operation,ctrls=None):
        if ctrls and any(wire_adapter.dynamic(visitor,operand) for operand in operation.qubits or []):
            raise error_at(operation,'Runtime indexed custom-gate controls are not supported.')
        return wire_adapter.gate(visitor,operation,lambda proxy:gate(visitor,proxy,ctrls))
    def indexed_measurement(visitor,operation):
        return wire_adapter.measurement(visitor,operation,lambda proxy:original_measurement(visitor,proxy))
    def indexed_reset(visitor,operation):
        return wire_adapter.reset(visitor,operation,lambda proxy:original_reset(visitor,proxy))
    def bit_function(value):
        return any(isinstance(item,ast.FunctionCall) and item.name.name in ('popcount','rotl','rotr') for item in nodes(value))
    def bitstring_boolean(value):
        return any(isinstance(item,ast.Cast) and isinstance(item.type,ast.BoolType) and any(isinstance(child,ast.BitstringLiteral) for child in nodes(item.argument)) for item in nodes(value))
    def normalize_array(visitor,value,depth):
        result=copy.deepcopy(value)
        if hasattr(value,'_quantum_array_view'):result._quantum_array_view=map_view(value._quantum_array_view,lambda index:normalize(visitor,index,depth+1,typed=True))
        result._quantum_array_indices=[normalize(visitor,index,depth+1,typed=True) for index in value._quantum_array_indices]
        return result
    def normalize_numeric(visitor,value,depth=0):
        if hasattr(value,"_quantum_array"):return normalize_array(visitor,value,depth)
        if depth>=32:raise ValueError('Numeric expressions exceed 32 levels.')
        if isinstance(value,ast.Identifier) and value.name in getattr(visitor,'_quantum_numeric_names',{}):return copy.deepcopy(value)
        if isinstance(value,ast.FloatLiteral):return copy.deepcopy(value)
        if isinstance(value,ast.Cast):
            target=copy.deepcopy(value.type)
            if hasattr(target,'size') and target.size is not None:
                if runtime(visitor,target.size):raise ValueError('Numeric cast widths must be compile-time constants.')
                width=Qasm3ExprEvaluator.evaluate_expression(target.size,const_expr=True)[0]
                if type(width) is not int:raise ValueError('Numeric cast widths must be integers.')
                target.size=ast.IntegerLiteral(width)
            return ast.Cast(type=target,argument=normalize_numeric(visitor,value.argument,depth+1))
        if isinstance(value,ast.BinaryExpression):return ast.BinaryExpression(op=value.op,lhs=normalize_numeric(visitor,value.lhs,depth+1),rhs=normalize_numeric(visitor,value.rhs,depth+1))
        if isinstance(value,ast.UnaryExpression):return ast.UnaryExpression(op=value.op,expression=normalize_numeric(visitor,value.expression,depth+1))
        if isinstance(value,ast.FunctionCall) and value.name.name in NUMERIC_FUNCTIONS:
            return ast.FunctionCall(name=copy.deepcopy(value.name),arguments=[normalize_numeric(visitor,item,depth+1) for item in value.arguments])
        if not runtime(visitor,value) and not isinstance(value,(ast.BitstringLiteral,ast.IntegerLiteral,ast.BooleanLiteral)):
            result=Qasm3ExprEvaluator.evaluate_expression(value)[0]
            if type(result) is float:return ast.FloatLiteral(result)
        return normalize(visitor,value,depth,typed=True)
    def normalize(visitor, value, depth=0, cast_distance=False, typed=False):
        if hasattr(value,"_quantum_array"):
            result=normalize_array(visitor,value,depth)
            return ast.Cast(type=ast.BoolType(),argument=result) if value._quantum_array['boolean'] and not getattr(value,'_quantum_array_extent',False) else result
        if contains_numeric(value,getattr(visitor,'_quantum_numeric_names',{})):return normalize_numeric(visitor,value,depth)
        typed=typed or any(isinstance(item,ast.Identifier) and item.name in integers(visitor) for item in nodes(value)) or (runtime(visitor,value) and any(isinstance(item,ast.Cast) and isinstance(item.type,(ast.IntType,ast.UintType)) for item in nodes(value)))
        if depth >= 32:
            raise ValueError('Classical expressions exceed 32 levels.')
        registers = visitor._global_creg_size_map
        if isinstance(value,ast.Identifier) and value.name in getattr(visitor,'_quantum_boolean_names',set()):
            result=ast.Cast(type=ast.BoolType(),argument=copy.deepcopy(value))
            result._quantum_boolean_value=True
            return result
        if isinstance(value, ast.Identifier) and (value.name in registers or value.name in integers(visitor)):
            return copy.deepcopy(value)
        if isinstance(value, ast.IndexedIdentifier):
            if len(value.indices)!=1:
                raise ValueError('Expected one classical index dimension.')
            value = ast.IndexExpression(collection=value.name, index=value.indices[0])
        if isinstance(value, ast.IndexExpression) and isinstance(value.collection, ast.Identifier) and value.collection.name in registers:
            def integer(item):
                if runtime(visitor,item):
                    raise ValueError('Runtime classical indices are not yet supported.')
                result = Qasm3ExprEvaluator.evaluate_expression(item)[0]
                if type(result) is not int:
                    raise ValueError('Classical indices must be integers.')
                return ast.IntegerLiteral(result)
            index = value.index
            if isinstance(index, ast.DiscreteSet):
                index = ast.DiscreteSet(values=[integer(item) for item in index.values])
            elif isinstance(index, list) and len(index) == 1:
                item = index[0]
                if isinstance(item, ast.RangeDefinition):
                    item = ast.RangeDefinition(start=None if item.start is None else integer(item.start),
                                              end=None if item.end is None else integer(item.end),
                                              step=None if item.step is None else integer(item.step))
                else:
                    item = integer(item)
                index = [item]
            else:
                raise ValueError('Expected one classical index or slice.')
            return ast.IndexExpression(collection=copy.deepcopy(value.collection), index=index)
        if isinstance(value,ast.FunctionCall) and value.name.name in ('popcount','rotl','rotr'):
            expected=1 if value.name.name=='popcount' else 2
            if len(value.arguments)!=expected:raise ValueError('Wrong number of classical bit-function arguments.')
            return ast.FunctionCall(name=copy.deepcopy(value.name),arguments=[normalize(visitor,item,depth+1,cast_distance=(value.name.name in ('rotl','rotr') and index==1)) for index,item in enumerate(value.arguments)])
        if isinstance(value,ast.Cast) and isinstance(value.type,ast.BoolType) and (typed or runtime(visitor,value) or bit_function(value) or bitstring_boolean(value)):
            return ast.Cast(type=ast.BoolType(),argument=normalize(visitor,value.argument,depth+1,typed=typed))
        if isinstance(value,ast.Cast) and isinstance(value.type,(ast.IntType,ast.UintType,ast.BitType)) and (typed or cast_distance or runtime(visitor,value)):
            if isinstance(value.type,ast.BitType) and value.type.size is None:raise ValueError('Runtime bit-register casts require an explicit width.')
            if value.type.size is not None and runtime(visitor,value.type.size):raise ValueError("Integer cast widths must be compile-time constants.")
            size=0 if value.type.size is None else Qasm3ExprEvaluator.evaluate_expression(value.type.size)[0]
            if type(size) is not int or not 0<=size<=64 or (size==0 and value.type.size is not None):raise ValueError('Integer cast width must be 1–64.')
            argument=normalize(visitor,value.argument,depth+1,typed=typed)
            scalar=(isinstance(argument,ast.Identifier) and argument.name in getattr(visitor,'_quantum_scalar_bits',set()) or
                    isinstance(argument,ast.IndexExpression) and isinstance(argument.index,list) and
                    len(argument.index)==1 and isinstance(argument.index[0],ast.IntegerLiteral))
            if scalar and isinstance(value.type,(ast.IntType,ast.UintType)):
                # Scalar bits are Boolean values; bit[1] and one-element slices
                # remain registers and keep width-matched reinterpretation.
                argument=ast.Cast(type=ast.BoolType(),argument=argument)
            return ast.Cast(type=type(value.type)(size=ast.IntegerLiteral(size)),argument=argument)
        if isinstance(value, ast.Concatenation):
            return ast.Concatenation(lhs=normalize(visitor,value.lhs,depth+1), rhs=normalize(visitor,value.rhs,depth+1))
        if isinstance(value, ast.BinaryExpression):
            if not typed and not runtime(visitor,value) and not bit_function(value) and not any(isinstance(item,ast.BitstringLiteral) for item in nodes(value)):
                result=Qasm3ExprEvaluator.evaluate_expression(value)[0]
                if type(result) not in (int,bool):raise ValueError('Expected an integer classical constant.')
                return ast.BooleanLiteral(result) if type(result) is bool else ast.IntegerLiteral(result)
            return ast.BinaryExpression(op=value.op, lhs=normalize(visitor,value.lhs,depth+1,typed=typed), rhs=normalize(visitor,value.rhs,depth+1,typed=typed))
        if isinstance(value, ast.UnaryExpression) and value.op.name in (('~','!','-') if typed else ('~','!')):
            return ast.UnaryExpression(op=value.op, expression=normalize(visitor,value.expression,depth+1,typed=typed))
        if isinstance(value, (ast.IntegerLiteral,ast.BooleanLiteral,ast.BitstringLiteral)):
            return copy.deepcopy(value)
        if runtime(visitor,value):
            raise ValueError('Unsupported runtime classical expression: '+type(value).__name__)
        result = Qasm3ExprEvaluator.evaluate_expression(value)[0]
        if type(result) not in (int,bool):
            raise ValueError('Classical bit expressions require integer or Boolean values.')
        return ast.IntegerLiteral(int(result))
    def require_compile_time_array(visitor, statement, value):
        # Preserved branches are emitted, not executed. Letting the compiler
        # mutate array storage here would leak one branch's value into another.
        if getattr(visitor,'_quantum_runtime_branch_depth',0) or runtime(visitor,value) or any(isinstance(item,ast.QuantumMeasurement) for item in nodes(value)):
            raise error_at(statement,'Compile-time arrays cannot depend on runtime values or be modified in runtime control flow.')
    def assignment(visitor, statement):
        with diagnostic_context(statement):
            result = assignment_body(visitor, statement)
        for item in result:
            if getattr(item, 'span', None) is None:
                copy_span(item, statement)
        return result

    def assignment_body(visitor, statement):
        if hasattr(statement.lvalue,'_quantum_array'):
            target=normalize_array(visitor,statement.lvalue,0);info=target._quantum_array
            value=normalize_numeric(visitor,statement.rvalue) if info['kind'] in ('Float','Angle') else normalize(visitor,statement.rvalue,typed=True)
            if statement.op.name!='=':
                operation=statement.op.name[:-1]
                if info['boolean'] or operation not in ('+','-','*','/','%','**','&','|','^','<<','>>'):raise error_at(statement,'Unsupported array compound assignment.')
                value=ast.BinaryExpression(op=ast.BinaryOperator[operation],lhs=copy.deepcopy(target),rhs=value)
            if info['boolean']:value=ast.Cast(type=ast.BoolType(),argument=value)
            return [] if visitor._check_only else [ast.ClassicalAssignment(lvalue=target,op=ast.AssignmentOperator['='],rvalue=value)]

        name=statement.lvalue.name
        name=name.name if isinstance(name,ast.Identifier) else name
        variable=visitor._scope_manager.get_from_visible_scope(name)
        if variable is not None and getattr(variable,'dims',None) and not isinstance(variable.base_type,ast.BitType):
            require_compile_time_array(visitor,statement,[statement.lvalue,statement.rvalue])
        if in_function(visitor):return original_assignment(visitor,statement)
        if getattr(statement,"_quantum_clear",False):
            return [] if visitor._check_only else [copy.deepcopy(statement)]
        name = statement.lvalue.name
        name = name.name if isinstance(name,ast.Identifier) else name
        if name in getattr(visitor,'_quantum_numeric_names',{}):
            target=copy.deepcopy(statement.lvalue)
            if not isinstance(target,ast.Identifier):raise ValueError('Numeric variable indexing is not supported; use explicit bit casts.')
            value=normalize_numeric(visitor,statement.rvalue)
            if statement.op.name!='=':
                operation=statement.op.name[:-1]
                if operation not in ('+','-','*','/','**','&','|','^','<<','>>'):raise ValueError('Unsupported numeric compound assignment.')
                value=ast.BinaryExpression(op=ast.BinaryOperator[operation],lhs=copy.deepcopy(target),rhs=value)
            return [] if visitor._check_only else [ast.ClassicalAssignment(lvalue=target,op=ast.AssignmentOperator['='],rvalue=value)]
        integer_target = name in integers(visitor)
        if name not in visitor._global_creg_size_map and not integer_target:
            return original_assignment(visitor,statement)
        boolean_target=name in getattr(visitor,'_quantum_boolean_names',set())
        target = copy.deepcopy(statement.lvalue) if boolean_target else normalize(visitor,statement.lvalue)
        value = normalize(visitor,statement.rvalue,typed=integer_target)
        if boolean_target:
            if statement.op.name!='=':raise ValueError('Boolean compound assignments are not yet supported.')
            def implicit_boolean(item):
                if isinstance(item,ast.Identifier) and item.name in visitor._global_creg_size_map:
                    return item.name in getattr(visitor,'_quantum_scalar_bits',set())
                if isinstance(item,ast.BitstringLiteral):return False
                if isinstance(item,ast.IndexExpression):
                    return isinstance(item.index,list) and len(item.index)==1 and isinstance(item.index[0],ast.IntegerLiteral)
                if isinstance(item,ast.BinaryExpression) and item.op.name in ('&','|','^','<<','>>'):
                    return implicit_boolean(item.lhs) and (item.op.name in ('<<','>>') or implicit_boolean(item.rhs))
                if isinstance(item,ast.UnaryExpression) and item.op.name=='~':return implicit_boolean(item.expression)
                if isinstance(item,ast.FunctionCall) and item.name.name in ('rotl','rotr'):
                    return bool(item.arguments) and implicit_boolean(item.arguments[0])
                return True
            if not implicit_boolean(value):raise ValueError('Convert bit-register values explicitly with bool(...) before Boolean assignment.')
            converted=ast.Cast(type=ast.BoolType(),argument=value);converted._quantum_implicit_boolean=True
            value=ast.Cast(type=ast.UintType(size=ast.IntegerLiteral(1)),argument=converted)
        if statement.op.name != '=':
            operation = statement.op.name[:-1]
            if operation not in (('+','-','*','/','%','**') if integer_target else ('&','|','^','<<','>>')):
                raise ValueError('Unsupported classical assignment: '+statement.op.name)
            value = ast.BinaryExpression(op=ast.BinaryOperator[operation],lhs=copy.deepcopy(target),rhs=value)
        return [] if visitor._check_only else [ast.ClassicalAssignment(lvalue=target,op=ast.AssignmentOperator['='],rvalue=value)]
    def declaration(visitor, statement):
        if isinstance(statement.type,ast.ArrayType):
            require_compile_time_array(visitor,statement,[statement.type,statement.init_expression])
            count=1
            for dimension in statement.type.dimensions:
                size=Qasm3ExprEvaluator.evaluate_expression(dimension,const_expr=True)[0]
                if type(size) is not int or size<=0:
                    raise error_at(statement,'Compile-time array dimensions must be positive integers.')
                count*=size
                if count>65536:raise error_at(statement,'Compile-time arrays exceed the 65536-element compilation budget.')
            retained=getattr(visitor,'_quantum_array_elements',0)+count
            if retained>65536:raise error_at(statement,'Compile-time arrays exceed the 65536-element compilation budget.')
            visitor._quantum_array_elements=retained
        if in_function(visitor):return original_declaration(visitor,statement)
        if isinstance(statement.type,ast.BitType) and statement.type.size is None:
            visitor._quantum_scalar_bits=getattr(visitor,'_quantum_scalar_bits',set())|{statement.identifier.name}
        if isinstance(statement.type,NUMERIC_TYPES):
            kind='Float' if isinstance(statement.type,ast.FloatType) else 'Angle'
            width=64 if statement.type.size is None else Qasm3ExprEvaluator.evaluate_expression(statement.type.size,const_expr=True)[0]
            if type(width) is not int or (width not in (32,64) if kind=='Float' else not 1<=width<=64):raise error_at(statement,'Use float32/64 or angle widths 1–64.')
            bare=copy.deepcopy(statement);bare.init_expression=None;bare.type.size=ast.IntegerLiteral(width)
            original_declaration(visitor,bare)
            visitor._quantum_numeric_names=dict(getattr(visitor,'_quantum_numeric_names',{}),**{statement.identifier.name:(kind,width)})
            result=[] if visitor._check_only else [bare]
            if statement.init_expression is not None:result+=assignment(visitor,copy_span(ast.ClassicalAssignment(lvalue=copy.deepcopy(statement.identifier),op=ast.AssignmentOperator['='],rvalue=statement.init_expression), statement))
            return result
        if isinstance(statement.type,RUNTIME_SCALAR_TYPES) and statement.identifier.name in runtime_integer_names:
            if getattr(statement,'_quantum_range_capture',False):
                with diagnostic_context(statement):
                    require_range_integer(normalize(visitor,statement.init_expression,typed=True),statement)
            boolean=isinstance(statement.type,ast.BoolType)
            size = ast.IntegerLiteral(1) if boolean else statement.type.size
            if size is not None and runtime(visitor,size):raise error_at(statement,'Integer widths must be compile-time constants.')
            width = 0 if size is None else Qasm3ExprEvaluator.evaluate_expression(size, const_expr=True)[0]
            if type(width) is not int or not 0<=width<=64 or (width==0 and size is not None):raise error_at(statement,'Integer width must be 1–64, or omitted.')
            bare=copy.deepcopy(statement);bare.init_expression=None
            # Let the compiler validate the declaration and register its name,
            # but keep the value undefined for the runtime interpreter.
            original_declaration(visitor,bare)
            visitor._quantum_integer_names=integers(visitor)|{statement.identifier.name}
            if boolean:
                visitor._quantum_boolean_names=getattr(visitor,'_quantum_boolean_names',set())|{statement.identifier.name}
                bare.type=ast.UintType()
            bare.type.size=ast.IntegerLiteral(width)
            result=[] if visitor._check_only else [bare]
            if statement.init_expression is not None:
                result+=assignment(visitor,copy_span(ast.ClassicalAssignment(lvalue=copy.deepcopy(statement.identifier),op=ast.AssignmentOperator['='],rvalue=statement.init_expression), statement))
            return result
        if not isinstance(statement.type,ast.BitType) or statement.init_expression is None or isinstance(statement.init_expression,ast.QuantumMeasurement):
            return original_declaration(visitor,statement)
        bare = copy.deepcopy(statement);bare.init_expression=None
        result = original_declaration(visitor,bare)
        initial = copy_span(ast.ClassicalAssignment(lvalue=copy.deepcopy(statement.identifier),op=ast.AssignmentOperator['='],rvalue=statement.init_expression), statement)
        return result+assignment(visitor,initial)
    def branch(visitor, statement, force=False):
        if in_function(visitor):return original_branch(visitor,statement)
        force=force or any(isinstance(item,(WireReferenceCheck,QuantumSelectorTypeCheck)) for item in nodes(statement))
        if not force and not runtime(visitor,statement.condition) and not bit_function(statement.condition) and not bitstring_boolean(statement.condition):
            return original_branch(visitor, statement)
        # Preserve the expression and choose the body only during execution.
        condition = normalize(visitor,statement.condition)
        for item in nodes(condition):
            if isinstance(item,ast.Identifier) and item.name in visitor._global_creg_size_map:
                visitor._is_branch_clbits.update((item.name,bit) for bit in range(visitor._global_creg_size_map[item.name]))
        if visitor._in_branching_statement >= 32:
            raise error_at(statement, 'Classical circuit branches exceed 32 levels.')
        visitor._scope_manager.push_context(Context.BLOCK)
        visitor._scope_manager.push_scope({})
        visitor._scope_manager.increment_scope_level()
        visitor._in_branching_statement += 1
        visitor._quantum_runtime_branch_depth=getattr(visitor,'_quantum_runtime_branch_depth',0)+1
        try:
            yes = visitor.visit_basic_block(statement.if_block)
            no = visitor.visit_basic_block(statement.else_block)
            result=ast.BranchingStatement(condition=condition, if_block=yes, else_block=no)
            result.span=statement.span
            return [] if visitor._check_only else [result]
        finally:
            visitor._quantum_runtime_branch_depth-=1
            visitor._scope_manager.decrement_scope_level()
            visitor._scope_manager.pop_scope()
            visitor._scope_manager.restore_context()
            visitor._in_branching_statement -= 1
            if not visitor._in_branching_statement:
                visitor._update_branching_gate_depths()
    def wire_reference_check(visitor,statement):
        if visitor._check_only:return []
        targets=[]
        widths=statement.widths or [1]*len(statement.targets)
        for operand,width in zip(statement.targets,widths):
            group=wire_adapter.group(visitor,operand,force=width==1)
            if len(group)!=width:raise error_at(statement,'Quantum argument width does not match its parameter.')
            targets.extend(group)
        result=WireReferenceCheck(targets=targets);result.span=statement.span
        return [result]
    def visit_map(visitor):
        mapping=original_visit_map(visitor)
        mapping[WireReferenceCheck]=lambda statement: wire_reference_check(visitor,statement)
        def selector_type(statement):
            wire_adapter.require_integer_index(visitor,statement.index)
            return []
        mapping[QuantumSelectorTypeCheck]=selector_type
        mapping[ArrayCopyStatement]=lambda statement: [] if visitor._check_only else [copy_span(ArrayCopyStatement(destination=map_view(statement.destination,lambda value:normalize(visitor,value,typed=True)),sources=[map_view(view,lambda value:normalize(visitor,value,typed=True)) for view in statement.sources]), statement)]
        mapping[ArrayReferenceCheck]=lambda statement: [] if visitor._check_only else [copy_span(ArrayReferenceCheck(views=[map_view(view,lambda value:normalize(visitor,value,typed=True)) for view in statement.views],shapes=statement.shapes), statement)]
        mapping[ast.EndStatement]=lambda statement: [] if visitor._check_only else [copy.deepcopy(statement)]
        return mapping
    def transfer(visitor, statement):
        if in_function(visitor):return (original_break if isinstance(statement,ast.BreakStatement) else original_continue)(visitor,statement)
        if not getattr(statement,"_quantum_loop_transfer",False):
            raise error_at(statement, "A loop transfer must target a runtime while loop.")
        return [] if visitor._check_only else [copy.deepcopy(statement)]
    def while_loop(visitor, statement):
        if in_function(visitor):return original_while(visitor,statement)
        # Compile one body, never evaluate or unroll its runtime condition here.
        # Branch compilation supplies the same scoped block and gate bookkeeping.
        for item in nodes(statement):
            if isinstance(item,(ast.QubitDeclaration,ast.QuantumGateDefinition,ast.SubroutineDefinition)):
                raise error_at(item,'Global declarations are not allowed in runtime loops.')
        proxy=copy_span(ast.BranchingStatement(condition=statement.while_condition,if_block=statement.block,else_block=[]),statement)
        compiled=branch(visitor,proxy,force=True)
        return [copy_span(ast.WhileLoop(while_condition=item.condition,block=item.if_block),statement) for item in compiled]
    def switch(visitor, statement):
        if in_function(visitor):return original_switch(visitor,statement)
        target=normalize(visitor,statement.target)
        def boolean_expression(value):
            return (isinstance(value,ast.UnaryExpression) and value.op.name=='!' or
                    isinstance(value,ast.BinaryExpression) and value.op.name in ('==','!=','<','<=','>','>=','&&','||'))
        def integer_target(value, promoted=False):
            # Arithmetic promotes Boolean operands to integers, but a bare
            # Boolean switch target still requires an explicit integer cast.
            if promoted and (isinstance(value,ast.BooleanLiteral) or
                             isinstance(value,ast.Cast) and isinstance(value.type,ast.BoolType) or
                             boolean_expression(value)):
                return True
            if isinstance(value,ast.IntegerLiteral):return True
            if isinstance(value,ast.Identifier):
                variable=visitor._scope_manager.get_from_visible_scope(value.name)
                return variable is not None and isinstance(variable.base_type,(ast.IntType,ast.UintType))
            if isinstance(value,ast.Cast):return isinstance(value.type,(ast.IntType,ast.UintType))
            if isinstance(value,ast.UnaryExpression):return value.op.name in ('-','~') and integer_target(value.expression,True)
            if isinstance(value,ast.BinaryExpression):
                return value.op.name in ('+','-','*','/','%','**','<<','>>','&','|','^') and integer_target(value.lhs,True) and integer_target(value.rhs,True)
            if isinstance(value,ast.FunctionCall):
                return value.name.name=='popcount' or value.name.name in ('rotl','rotr') and integer_target(value.arguments[0])
            return False
        if not integer_target(target):raise error_at(statement,'Switch targets require an integer expression; use an explicit integer cast.')
        def promote_operands(value):
            # The integer evaluator represents predicates through a Boolean
            # cast so it can preserve short-circuiting and undefined reads.
            if boolean_expression(value):return ast.Cast(type=ast.BoolType(),argument=value)
            if isinstance(value,ast.UnaryExpression):value.expression=promote_operands(value.expression)
            elif isinstance(value,ast.BinaryExpression):
                value.lhs=promote_operands(value.lhs);value.rhs=promote_operands(value.rhs)
            return value
        target=promote_operands(copy.deepcopy(statement.target))
        if not statement.cases:raise error_at(statement,'Switch statements require at least one case.')
        seen=set();cases=[]
        for labels,body in statement.cases:
            values=[]
            for label in labels:
                if runtime(visitor,label):raise error_at(label,'Switch case labels must be integer constants.')
                value=Qasm3ExprEvaluator.evaluate_expression(label,const_expr=True,reqd_type=ast.IntType)[0]
                if type(value) is not int:raise error_at(label,'Switch case labels must be integer constants.')
                if value in seen:raise error_at(label,'Duplicate switch case value: '+str(value))
                seen.add(value);values.append(value)
            if not values:raise error_at(statement, 'Switch cases require at least one label.')
            cases.append((values,body.statements))
        bodies=[body for _,body in cases]+([] if statement.default is None else [statement.default.statements])
        for body in bodies:
            for item in body:
                if isinstance(item,(ast.QubitDeclaration,ast.QuantumGateDefinition,ast.SubroutineDefinition)) or isinstance(item,ast.ClassicalDeclaration) and isinstance(item.type,ast.ArrayType):
                    raise error_at(item,'Global declarations are not allowed in switch cases.')
        # A branch chooses exactly one body. Repeated target reads happen only
        # while matching labels, before any selected body can change storage.
        tail=[] if statement.default is None else statement.default.statements
        for values,body in reversed(cases):
            condition=None
            for value in values:
                match=ast.BinaryExpression(op=ast.BinaryOperator['=='],lhs=copy.deepcopy(target),rhs=ast.IntegerLiteral(value))
                condition=match if condition is None else ast.BinaryExpression(op=ast.BinaryOperator['||'],lhs=condition,rhs=match)
            tail=[copy_span(ast.BranchingStatement(condition=condition,if_block=body,else_block=tail), statement)]
        return branch(visitor,tail[0])
    def register_range(range_def, qreg_size, is_qubit_reg, op_node=None):
        # OpenQASM index ranges include their endpoint, unlike Python slices.
        start = 0 if range_def.start is None else Qasm3ExprEvaluator.evaluate_expression(range_def.start)[0]
        end = qreg_size-1 if range_def.end is None else Qasm3ExprEvaluator.evaluate_expression(range_def.end)[0]
        step = 1 if range_def.step is None else Qasm3ExprEvaluator.evaluate_expression(range_def.step)[0]
        if any(type(value) is not int for value in (start, end, step)) or step == 0:
            raise error_at(op_node,'Register ranges require integer bounds and a nonzero integer step.')
        for index in (start, end):
            Qasm3Validator.validate_register_index(index, qreg_size, qubit=is_qubit_reg, op_node=op_node)
        return list(range(start, end+(1 if step > 0 else -1), step))
    def phase(visitor, operation, inverse=False, ctrls=None):
        if not ctrls:
            return original(visitor, operation, inverse, ctrls)
        value = Qasm3ExprEvaluator.evaluate_expression(operation.argument)[0]
        if inverse:
            value = -value
        if len(ctrls) not in (1,2):
            raise error_at(operation,"Controlled global phase currently supports one or two controls.")
        return [copy_span(ast.QuantumGate(modifiers=[], name=ast.Identifier("p" if len(ctrls)==1 else "cp"),
                                arguments=[ast.FloatLiteral(value)], qubits=list(ctrls)), operation)]
    QasmVisitor._visit_forin_loop = for_loop
    QasmVisitor._visit_phase_operation = phase
    QasmVisitor._visit_generic_gate_operation = source_gate
    Qasm3Transformer.get_qubits_from_range_definition = staticmethod(register_range)
    if preserve_branches:
        QasmVisitor._visit_generic_gate_operation = indexed_gate
        QasmVisitor._visit_measurement = indexed_measurement
        QasmVisitor._visit_reset = indexed_reset
        QasmVisitor._visit_function_call = function_call
        QasmVisitor._construct_visit_map = visit_map
        QasmVisitor._visit_switch_statement = switch
        QasmVisitor._visit_branching_statement = branch
        QasmVisitor._visit_break = transfer
        QasmVisitor._visit_continue = transfer
        QasmVisitor._visit_while_loop = while_loop
        QasmVisitor._visit_classical_assignment = assignment
        QasmVisitor._visit_classical_declaration = declaration
    try:
        module.unroll(max_loop_iters=4096, external_gates=list(primitives))
    finally:
        QasmVisitor._visit_generic_gate_operation = original_gate
        QasmVisitor._visit_measurement = original_measurement
        QasmVisitor._visit_reset = original_reset
        QasmVisitor._visit_forin_loop = original_for
        QasmVisitor._visit_phase_operation = original
        Qasm3Transformer.get_qubits_from_range_definition = staticmethod(original_range)
        QasmVisitor._visit_switch_statement = original_switch
        QasmVisitor._visit_branching_statement = original_branch
        QasmVisitor._construct_visit_map = original_visit_map
        QasmVisitor._visit_break = original_break
        QasmVisitor._visit_continue = original_continue
        QasmVisitor._visit_while_loop = original_while
        QasmVisitor._visit_classical_assignment = original_assignment
        QasmVisitor._visit_classical_declaration = original_declaration
        QasmVisitor._visit_function_call = original_function


GATES = {name.lower(): name for name in (
    'H', 'X', 'Y', 'Z', 'S', 'T', 'Sdg', 'Tdg', 'SX', 'SXdg',
    'Rx', 'Ry', 'Rz', 'P', 'CZ', 'SWAP', 'CCX', 'CY', 'CH', 'CCZ',
    'CSWAP', 'CP', 'CRx', 'CRy', 'CRz', 'Rxx', 'Ryy', 'Rzz', 'Rzx')}
GATES.update(cx='CNOT', cnot='CNOT', u='U3', U='U3', u3='U3')
GATES.update(u1='P')
GATES.update(iswap='iSWAP')

def gate_steps(statement, wire, published_u=False):
    with diagnostic_context(statement):
        return _gate_steps(statement, wire, published_u)


def _gate_steps(statement, wire, published_u=False):
    name = statement.name.name
    if name not in GATES and name not in ('id', 'i', 'u2'):
        raise ValueError('The editor cannot represent compiled gate: ' + name)
    args = [number(a) for a in statement.arguments]
    wires = [wire(q) for q in statement.qubits]
    gate = GATES.get(name, name)
    phase = 0.0
    if published_u and name == 'U':
        if len(args) != 3:
            raise ValueError('U requires three parameters.')
        # The published OpenQASM 3 matrix is exp(i*theta/2) times the
        # IBM/Qiskit cos/sin matrix. Keep this phase when adding controls.
        phase = float(args[0]) / 2
    if name == 'u2':
        if len(args) != 2:
            raise ValueError('u2 requires two parameters.')
        gate, args = 'U3', [format(math.pi / 2, '.17g')] + args
    prefix, suffix, repeats = [], [], 1
    offsets, offset = {}, 0
    for modifier in statement.modifiers:
        if modifier.modifier.name in ('ctrl', 'negctrl'):
            value = 1.0 if modifier.argument is None else float(number(modifier.argument))
            if not value.is_integer() or not 1 <= value <= 7:
                raise ValueError('Invalid control count.')
            offsets[id(modifier)] = offset
            offset += int(value)
    for modifier in reversed(statement.modifiers):
        kind = modifier.modifier.name
        if kind == 'pow':
            value = float(number(modifier.argument))
            if not value.is_integer() or abs(value) > 64:
                raise ValueError('Gate powers must be integers between -64 and 64.')
            repeats *= abs(int(value))
            if repeats > 64:
                raise ValueError('The gate power exceeds 64 steps.')
            if value >= 0:
                continue
            kind = 'inv'
        if kind == 'inv':
            phase = -phase
            inverse = {'S':'Sdg', 'Sdg':'S', 'T':'Tdg', 'Tdg':'T', 'SX':'SXdg', 'SXdg':'SX',
                       'iSWAP':'iSWAPdg', 'iSWAPdg':'iSWAP', 'CiSWAP':'CiSWAPdg', 'CiSWAPdg':'CiSWAP'}
            if gate in inverse:
                gate = inverse[gate]
            elif gate in ('U3', 'CU3'):
                args = [number(ast.FloatLiteral(-float(args[i]))) for i in (0,2,1)]
            elif args:
                args = [number(ast.FloatLiteral(-float(a))) for a in args]
            elif gate not in ('H','X','Y','Z','CNOT','CZ','CY','CH','CCX','CCZ','SWAP','CSWAP','id','i'):
                raise ValueError('Unsupported inverse gate: ' + gate)
        elif kind in ('ctrl', 'negctrl'):
            controls = 1 if modifier.argument is None else int(number(modifier.argument))
            # Fixed phase gates are P(theta), including their relative phase.
            fixed_phase = {'S': math.pi/2, 'Sdg': -math.pi/2,
                           'T': math.pi/4, 'Tdg': -math.pi/4}
            if gate in fixed_phase:
                if args:
                    raise ValueError('Fixed phase gates do not accept parameters.')
                args = [format(fixed_phase[gate], '.17g')]
                gate = 'P'
            mapping = {'X':'CNOT','Y':'CY','Z':'CZ','H':'CH','P':'CP','Rx':'CRx','Ry':'CRy','Rz':'CRz','CNOT':'CCX','CZ':'CCZ','SWAP':'CSWAP','U3':'CU3'}
            mapping.update(iSWAP='CiSWAP', iSWAPdg='CiSWAPdg')
            for _ in range(controls):
                if gate not in mapping:
                    raise ValueError('Controlled gate is not representable: ' + gate)
                gate = mapping[gate]
            if kind == 'negctrl':
                start = offsets[id(modifier)]
                selected = wires[start:start+controls]
                prefix = [{'Gate':'X','Angle':'','Wires':[w]} for w in selected] + prefix
                suffix += [{'Gate':'X','Angle':'','Wires':[w]} for w in reversed(selected)]
        else:
            raise ValueError('Unsupported gate modifier: ' + kind)
    required = 3 if gate in ('CCX','CCZ','CSWAP','CiSWAP','CiSWAPdg') else 2 if gate in ('CNOT','CZ','CY','CH','SWAP','CP','CRx','CRy','CRz','Rxx','Ryy','Rzz','Rzx','CU3','iSWAP','iSWAPdg') else 1
    parameters = 3 if gate in ('U3','CU3') else 1 if gate in ('Rx','Ry','Rz','P','CP','CRx','CRy','CRz','Rxx','Ryy','Rzz','Rzx') else 0
    if len(wires) != required or len(set(wires)) != len(wires) or len(args) != parameters:
        raise ValueError('Incorrect qubit or parameter count for ' + name)
    if gate in ('id','i'):
        return []
    operations = ([{'Gate':g,'Angle':a,'Wires':wires} for g,a in
                   [('CP',args[2]),('CRy',args[0]),('CP',args[1])]] if gate=='CU3' else
                  [{'Gate':gate,'Angle':','.join(args),'Wires':wires}]) * repeats
    if gate == 'iSWAPdg':
        # iSWAP^-1 = (Z tensor Z) iSWAP, with no dropped global phase.
        operations = ([{'Gate':'iSWAP','Angle':'','Wires':wires}] +
                      [{'Gate':'Z','Angle':'','Wires':[w]} for w in wires]) * repeats
    elif gate in ('CiSWAP','CiSWAPdg'):
        # iSWAP = SWAP CZ (S tensor S). Control every factor, including phase.
        angle = format((-1 if gate.endswith('dg') else 1) * math.pi/2, '.17g')
        operations = ([{'Gate':'CP','Angle':angle,'Wires':[wires[0],w]} for w in wires[1:]] +
                      [{'Gate':'CCZ','Angle':'','Wires':wires},
                       {'Gate':'CSWAP','Angle':'','Wires':wires}]) * repeats
    if phase and repeats:
        operations.append({'Gate':'P' if offset else 'GPhase',
                           'Angle':format(phase*repeats,'.17g'),'Wires':[wires[0]]})
    return prefix + operations + suffix


def nodes(value, skip_definitions=False):
    if is_dataclass(value):
        yield value
        if skip_definitions and isinstance(value,(ast.SubroutineDefinition,ast.QuantumGateDefinition)):return
        for field in fields(value):
            if field.name not in ('span', 'annotations'):
                yield from nodes(getattr(value, field.name),skip_definitions)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from nodes(item,skip_definitions)


def validate_variable_name(statement, name):
    if len(name.encode('utf-16-le')) // 2 <= 64:
        return
    kind = {ast.FloatType: 'Float', ast.AngleType: 'Angle', ast.BoolType: 'Boolean'}.get(type(statement.type), 'Integer')
    raise error_at(statement, f'{kind} variable names must fit 64 UTF-16 code units.')


def resolve_integer_scopes(program):
    """Give locals unique slots and preserve explicit scope-exit clears through unrolling.

    The compiler may flatten constant blocks and repeat loop bodies. Unique names
    prevent capture; clear markers retain lifetime boundaries after that flattening.
    Markers are private AST attributes, never syntax accepted from input text.
    """
    used={node.name for node in nodes(program) if isinstance(node,ast.Identifier)}
    scoped=set();serial=0
    def fresh(name):
        nonlocal serial
        base=name
        while len(base.encode('utf-16-le'))//2>44:base=base[:-1]
        while True:
            serial+=1;candidate=base+'_scope_'+str(serial)
            if candidate not in used:used.add(candidate);return candidate
    def expression(value,env):
        if hasattr(value,"_quantum_array_indices"):expression(value._quantum_array_indices,env)
        if hasattr(value,"_quantum_array_view"):expression(value._quantum_array_view,env)
        if isinstance(value,ast.Identifier):value.name=env.get(value.name,value.name)
        elif isinstance(value,list):
            for item in value:expression(item,env)
        elif is_dataclass(value):
            for field in fields(value):
                if field.name not in ('span','annotations') and not (isinstance(value,ast.FunctionCall) and field.name=='name'):
                    expression(getattr(value,field.name),env)
    def clear(name):
        result=ast.ClassicalAssignment(lvalue=ast.Identifier(name),op=ast.AssignmentOperator['='],rvalue=ast.IntegerLiteral(0))
        result._quantum_clear=True
        return result
    def block(body,parent,depth=0,declared=None,cleanup=(),loop_kind=None,origin=None):
        if depth>32:raise error_at(origin,'Classical scopes exceed 32 levels.')
        env=dict(parent);declared=set() if declared is None else set(declared);local=[];result=[]
        for statement in body:
            if isinstance(statement,(ast.ClassicalDeclaration,ast.ConstantDeclaration)):
                name=statement.identifier.name
                if name in declared:raise error_at(statement,'Duplicate declaration in one scope: '+name)
                declared.add(name);integer=isinstance(statement,ast.ClassicalDeclaration) and isinstance(statement.type,RUNTIME_SCALAR_TYPES)
                if depth and name in env and not integer:raise error_at(statement,'Non-integer shadowing is not yet supported by the importer.')
                expression(statement.type,env)
                renamed=fresh(name) if depth and (integer or isinstance(statement,ast.ConstantDeclaration)) else name
                if integer:
                    validate_variable_name(statement, name)
                    statement._quantum_scoped=depth>0
                    env[name]=renamed
                    if depth:scoped.add(renamed);local.append(renamed)
                expression(statement.init_expression,env)
                statement.identifier.name=renamed;env[name]=renamed
                result.append(statement)
            elif isinstance(statement,ast.BranchingStatement):
                expression(statement.condition,env)
                block(statement.if_block,env,depth+1,cleanup=cleanup+(local,),loop_kind=loop_kind,origin=statement);block(statement.else_block,env,depth+1,cleanup=cleanup+(local,),loop_kind=loop_kind,origin=statement)
                result.append(statement)
            elif isinstance(statement,ast.SwitchStatement):
                expression(statement.target,env)
                for labels,case in statement.cases:
                    expression(labels,env);block(case.statements,env,depth+1,cleanup=cleanup+(local,),loop_kind=loop_kind,origin=case)
                if statement.default is not None:block(statement.default.statements,env,depth+1,cleanup=cleanup+(local,),loop_kind=loop_kind,origin=statement.default)
                result.append(statement)
            elif isinstance(statement,ast.WhileLoop):
                expression(statement.while_condition,env)
                block(statement.block,env,depth+1,loop_kind="while",origin=statement);result.append(statement)
            elif isinstance(statement,ast.ForInLoop):
                expression(statement.type,env);expression(statement.set_declaration,env)
                if getattr(statement,'_quantum_runtime_for',False):
                    # A real local declaration gives the binding its own slot.
                    # The engine owns the independent cursor and clears the slot
                    # on loop exit; ordinary scope cleanup handles body locals.
                    binding=copy_span(ast.ClassicalDeclaration(type=copy.deepcopy(statement.type),identifier=copy.deepcopy(statement.identifier)),statement)
                    binding._quantum_for_binding=True
                    statement.block.insert(0,binding)
                    block(statement.block,env,depth+1,loop_kind="while",origin=statement)
                    statement.identifier=copy.deepcopy(binding.identifier)
                    result.append(statement);continue
                name=statement.identifier.name;renamed=fresh(name) if name in env else name
                statement.identifier.name=renamed;inner=dict(env);inner[name]=renamed
                block(statement.block,inner,depth+1,{name},loop_kind="for",origin=statement);result.append(statement)
            elif isinstance(statement,(ast.BreakStatement,ast.ContinueStatement)):
                if loop_kind!="while":
                    raise error_at(statement, "Break and continue currently require an enclosing while loop; for-loop transfer lowering is not yet supported.")
                # Clear only scopes crossed by the transfer, from inner to outer.
                for scope in reversed(cleanup+(local,)):
                    result.extend(clear(name) for name in reversed(scope))
                statement._quantum_loop_transfer=True;result.append(statement)
            elif isinstance(statement,ast.CompoundStatement):
                block(statement.statements,env,depth+1,cleanup=cleanup+(local,),loop_kind=loop_kind,origin=statement);result.extend(statement.statements)
            elif isinstance(statement,(ast.QuantumGateDefinition,ast.SubroutineDefinition)):
                result.append(statement)
            else:
                for item in nodes(statement):
                    if isinstance(item, ast.ClassicalDeclaration) and isinstance(item.type, RUNTIME_SCALAR_TYPES):
                        kind = 'Numeric' if isinstance(item.type, NUMERIC_TYPES) else 'Integer'
                        raise error_at(item, kind + ' declarations in this control structure are not yet supported.')
                if isinstance(statement,ast.QuantumGate):
                    expression(statement.arguments,env);expression(statement.modifiers,env);expression(statement.qubits,env)
                elif isinstance(statement,ast.QubitDeclaration):
                    expression(statement.size,env)
                else:expression(statement,env)
                result.append(statement)
        result.extend(clear(name) for name in reversed(local));body[:]=result
    block(program.statements,{})
    return scoped


def number(value):
    if not isinstance(value, (ast.IntegerLiteral, ast.FloatLiteral)):
        raise ValueError('An unresolved gate parameter remains after compilation.')
    if not math.isfinite(value.value):
        raise ValueError('Gate parameters must be finite.')
    return format(value.value, '.17g')


def lower_boolean_measurements(program):
    """Reuse one temporary measurement bit, copying each outcome into storage.

    The temporary is omitted from published outputs; Boolean variables keep
    independent values even after subsequent measurements overwrite the bit.
    """
    booleans={n.identifier.name for n in nodes(program) if isinstance(n,ast.ClassicalDeclaration) and isinstance(n.type,ast.BoolType)}
    if not booleans:return set()
    used={n.name for n in nodes(program) if isinstance(n,ast.Identifier)}
    name='_boolean_measurement';serial=0
    while name in used:serial+=1;name='_boolean_measurement_'+str(serial)
    changed=False
    first_origin=None
    def block(body):
        nonlocal changed,first_origin
        result=[]
        for statement in body:
            target=None;measurement=None
            if isinstance(statement,ast.ClassicalDeclaration) and isinstance(statement.type,ast.BoolType) and isinstance(statement.init_expression,ast.QuantumMeasurement):
                target=copy.deepcopy(statement.identifier)
                measurement=ast.QuantumMeasurementStatement(measure=statement.init_expression,target=ast.Identifier(name))
                statement.init_expression=None;result.append(statement)
            elif isinstance(statement,ast.QuantumMeasurementStatement) and isinstance(statement.target,ast.Identifier) and statement.target.name in booleans:
                target=copy.deepcopy(statement.target);measurement=copy.deepcopy(statement);measurement.target=ast.Identifier(name)
            if measurement is not None:
                if first_origin is None:first_origin=statement
                changed=True;result.append(copy_span(measurement,statement))
                result.append(copy_span(ast.ClassicalAssignment(lvalue=target,op=ast.AssignmentOperator['='],rvalue=ast.Identifier(name)),statement))
                continue
            if isinstance(statement,ast.BranchingStatement):block(statement.if_block);block(statement.else_block)
            elif isinstance(statement,ast.SwitchStatement):
                for _,case in statement.cases:block(case.statements)
                if statement.default is not None:block(statement.default.statements)
            elif isinstance(statement,(ast.ForInLoop,ast.WhileLoop)):block(statement.block)
            elif isinstance(statement,ast.CompoundStatement):block(statement.statements)
            result.append(statement)
        body[:]=result
    block(program.statements)
    if not changed:return set()
    program.statements.insert(0,copy_span(ast.ClassicalDeclaration(type=ast.BitType(),identifier=ast.Identifier(name)),first_origin))
    return {name}


def mark_runtime_ranges(program):
    """Classify bounds lexically before static transfer lowering changes scopes."""
    def runtime(value,env):
        return any(hasattr(n,"_quantum_array") or isinstance(n,ast.Identifier) and env.get(n.name,False) for n in nodes(value))
    def block(body,parent):
        env=dict(parent)
        for statement in body:
            if isinstance(statement,(ast.ClassicalDeclaration,ast.ConstantDeclaration)):
                env[statement.identifier.name]=isinstance(statement,ast.ClassicalDeclaration)
            elif isinstance(statement,ast.ForInLoop):
                dynamic=runtime(statement.set_declaration,env) or getattr(statement,'_quantum_runtime_for',False) or any(isinstance(item,(WireReferenceCheck,QuantumSelectorTypeCheck)) for item in nodes(statement.block))
                inner=dict(env);inner[statement.identifier.name]=dynamic
                block(statement.block,inner)
                # Static expansion duplicates nested runtime binding identities.
                # Classify bottom-up, including exported scalar snapshot loops,
                # without evaluating or converting any bound earlier.
                nested=any(getattr(child,'_quantum_runtime_for',False) for child in nodes(statement.block))
                if nested and not dynamic:
                    dynamic=True
                    inner[statement.identifier.name]=True
                    block(statement.block,inner)
                if dynamic:
                    if not isinstance(statement.set_declaration,ast.RangeDefinition) or not isinstance(statement.type,(ast.IntType,ast.UintType)):
                        raise error_at(statement,'Runtime for loops currently require an integer binding and a range.')
                    if statement.set_declaration.start is None or statement.set_declaration.end is None:
                        raise error_at(statement,'For-loop ranges require both endpoints.')
                    statement._quantum_runtime_for=True
            elif isinstance(statement,ast.WhileLoop):block(statement.block,env)
            elif isinstance(statement,ast.BranchingStatement):block(statement.if_block,env);block(statement.else_block,env)
            elif isinstance(statement,ast.CompoundStatement):block(statement.statements,env)
            elif isinstance(statement,ast.SwitchStatement):
                for _,case in statement.cases:block(case.statements,env)
                if statement.default is not None:block(statement.default.statements,env)
    block(program.statements,{})


def lower_for_transfers(program):
    """Retain static iteration bindings while transfers execute at runtime.

    Each active iteration runs in a one-pass while body. Continue exits that
    body; break also clears a flag that guards all later unrolled iterations.
    Scope resolution then inserts the normal lifetime cleanup for those exits.
    Nested loops own their own transfers and are transformed independently.
    """
    used={node.name for node in nodes(program) if isinstance(node,ast.Identifier)}
    serial=0
    def children(statement):
        if isinstance(statement,ast.BranchingStatement):return [statement.if_block,statement.else_block]
        if isinstance(statement,ast.CompoundStatement):return [statement.statements]
        if isinstance(statement,ast.SwitchStatement):return [case.statements for _,case in statement.cases]+([] if statement.default is None else [statement.default.statements])
        return []
    def targets_this_loop(body):
        return any(isinstance(statement,(ast.BreakStatement,ast.ContinueStatement)) or
                   any(targets_this_loop(child) for child in children(statement)) for statement in body)
    def block(body,target=None):
        nonlocal serial
        result=[]
        for statement in body:
            if isinstance(statement,ast.ForInLoop):
                if getattr(statement,'_quantum_runtime_for',False):
                    block(statement.block);result.append(statement)
                elif targets_this_loop(statement.block):
                    while True:
                        serial+=1;flag='_for_active_'+str(serial)
                        if flag not in used:used.add(flag);break
                    block(statement.block,flag)
                    iteration=copy_span(ast.WhileLoop(while_condition=ast.BooleanLiteral(True),block=statement.block+[copy_span(ast.BreakStatement(),statement)]),statement)
                    statement.block=[copy_span(ast.BranchingStatement(condition=ast.Identifier(flag),if_block=[iteration],else_block=[]),statement)]
                    declaration=copy_span(ast.ClassicalDeclaration(type=ast.BoolType(),identifier=ast.Identifier(flag),init_expression=ast.BooleanLiteral(True)),statement)
                    result.append(copy_span(ast.CompoundStatement(statements=[declaration,statement]),statement))
                else:
                    block(statement.block);result.append(statement)
            elif isinstance(statement,ast.WhileLoop):
                block(statement.block);result.append(statement)
            elif target is not None and isinstance(statement,(ast.BreakStatement,ast.ContinueStatement)):
                if isinstance(statement,ast.BreakStatement):
                    result.append(copy_span(ast.ClassicalAssignment(lvalue=ast.Identifier(target),op=ast.AssignmentOperator['='],rvalue=ast.BooleanLiteral(False)),statement))
                result.append(copy_span(ast.BreakStatement(),statement))
            else:
                for child in children(statement):block(child,target)
                result.append(statement)
        body[:]=result
    block(program.statements)


def lower_numerical_transfers(program):
    """Lower compile-time loop transfers without throwing away emitted gates."""
    used={node.name for node in nodes(program) if isinstance(node,ast.Identifier)}
    serial=0
    def fresh():
        nonlocal serial
        while True:
            serial+=1;name='_numerical_loop_'+str(serial)
            if name not in used:
                used.add(name);return name
    def declaration(name,value,origin):
        return copy_span(ast.ClassicalDeclaration(type=ast.BoolType(),identifier=ast.Identifier(name),init_expression=value),origin)
    def assign(name,value,origin):
        return copy_span(ast.ClassicalAssignment(lvalue=ast.Identifier(name),op=ast.AssignmentOperator['='],rvalue=value),origin)
    def guard(name,body,origin):
        return copy_span(ast.BranchingStatement(condition=ast.Identifier(name),if_block=body,else_block=[]),origin)
    def children(node):
        if isinstance(node,ast.BranchingStatement):return [node.if_block,node.else_block]
        if isinstance(node,ast.CompoundStatement):return [node.statements]
        if isinstance(node,ast.SwitchStatement):return [case.statements for _,case in node.cases]+([] if node.default is None else [node.default.statements])
        return []
    def transfers(body):
        return any(isinstance(node,(ast.BreakStatement,ast.ContinueStatement)) or any(transfers(child) for child in children(node)) for node in body)
    def block(body,target=None,bound=()):
        if target is not None:
            # Generated guards must not turn an invalid redeclaration in an
            # original block into legal shadowing in a synthetic inner scope.
            declared=set(bound)
            for item in body:
                identifier=(item.identifier if isinstance(item,(ast.ClassicalDeclaration,ast.ConstantDeclaration)) else
                            item.qubit if isinstance(item,ast.QubitDeclaration) else
                            item.target if isinstance(item,ast.AliasStatement) else None)
                if identifier is not None:
                    name=identifier.name
                    if name in declared:raise error_at(item,"Re-declaration of variable '"+name+"'")
                    declared.add(name)
        result=[]
        for index,node in enumerate(body):
            if isinstance(node,(ast.ForInLoop,ast.WhileLoop)):
                if transfers(node.block):
                    active,more=fresh(),fresh()
                    lowered=block(node.block,(active,more),[node.identifier.name] if isinstance(node,ast.ForInLoop) else [])
                    if isinstance(node,ast.WhileLoop):
                        # Evaluate the condition outside body-local bindings,
                        # and never evaluate it again after a taken break.
                        condition=copy.deepcopy(node.while_condition)
                        initial=ast.Cast(type=ast.BoolType(),argument=copy.deepcopy(condition))
                        result.append(declaration(active,initial,node))
                        node.while_condition=ast.Identifier(active)
                        node.block=[declaration(more,ast.BooleanLiteral(True),node),copy_span(ast.BranchingStatement(condition=ast.BooleanLiteral(True),if_block=lowered,else_block=[]),node)]
                        node.block.append(guard(active,[assign(active,ast.Cast(type=ast.BoolType(),argument=condition),node)],node))
                    else:
                        result.append(declaration(active,ast.BooleanLiteral(True),node))
                        node.block=[guard(active,[declaration(more,ast.BooleanLiteral(True),node)]+lowered,node)]
                else:node.block=block(node.block)
                result.append(node)
            elif isinstance(node,(ast.BreakStatement,ast.ContinueStatement)) and target is not None:
                active,more=target
                if isinstance(node,ast.BreakStatement):result.append(assign(active,ast.BooleanLiteral(False),node))
                result.append(assign(more,ast.BooleanLiteral(False),node))
                return result
            else:
                may_transfer=target is not None and any(transfers(child) for child in children(node))
                for child in children(node):child[:]=block(child,target)
                if isinstance(node,ast.SubroutineDefinition):node.body=block(node.body)
                result.append(node)
                # One guarded suffix keeps declarations visible to later
                # statements without executing them after a taken transfer.
                if may_transfer and index+1<len(body):
                    result.append(guard(target[1],block(body[index+1:],target),node))
                    return result
        return result
    program.statements[:]=block(program.statements)


def lower_output_declarations(program, classical):
    """Retain explicit result selection while PyQASM lowers ordinary storage."""
    outputs = set()
    top_level = {id(statement) for statement in program.statements}
    for node in nodes(program):
        if not isinstance(node, ast.IODeclaration):
            continue
        if not classical:
            raise error_at(node, 'Explicit input/output declarations require classical circuit import.')
        if node.io_identifier != ast.IOKeyword.output:
            raise error_at(node, 'Runtime input parameters are not yet supported by the circuit importer.')
        if id(node) not in top_level:
            raise error_at(node, 'Output declarations must be at program scope.')
        if not isinstance(node.type, ast.BitType):
            raise error_at(node, 'Explicit circuit outputs currently require bit or bit[n] declarations.')
        if node.identifier.name in outputs:
            raise error_at(node, 'Duplicate output declaration.')
        outputs.add(node.identifier.name)
    for i, node in enumerate(program.statements):
        if isinstance(node, ast.IODeclaration):
            declaration = ast.ClassicalDeclaration(type=node.type, identifier=node.identifier)
            declaration.span = node.span
            declaration.annotations = node.annotations
            program.statements[i] = declaration
    # Locals cease to exist when their scope exits. PyQASM can hoist their
    # storage while unrolling, so capture the public interface before lowering.
    return outputs or {
        node.identifier.name for node in program.statements
        if isinstance(node, ast.ClassicalDeclaration) and isinstance(node.type, ast.BitType)
    }


def declare_physical_wires(program):
    """Reserve physical slots 0..max before allocating any virtual registers."""
    identifiers = [node for node in nodes(program) if isinstance(node, ast.Identifier)]
    physical = [node for node in identifiers if node.name.startswith('$')]
    if not physical:
        return
    if not str(program.version).startswith('3'):
        raise error_at(physical[0], 'Physical qubits require OpenQASM 3.')
    names = {node.name for node in identifiers}
    prefix = '__quantum_physical_'
    while any(prefix + str(index) in names for index in range(25)):
        prefix += '_'
    width = 0
    for node in physical:
        digits = node.name[1:].lstrip('0') or '0'
        if len(digits) > 2 or int(digits) >= 25:
            raise error_at(node, 'Physical wire indices must be between 0 and 24.')
        index = int(digits)
        width = max(width, index + 1)
        node.name = prefix + str(index)
    program.statements[:0] = [
        ast.QubitDeclaration(ast.Identifier(prefix + str(index)), None)
        for index in range(width)
    ]


def convert(source, published_u=False, classical=False):
    if len(source.encode('utf-8')) > 262144:
        raise ValueError('OpenQASM input must be at most 256 KB.')
    module = pyqasm.loads(concatenation_program(source) or source)
    for node in nodes(module.original_program):
        if isinstance(node,ast.QuantumGate) and node.duration is not None:
            raise error_at(node,'Timed gates are not supported.')
    if '$' in source:
        declare_physical_wires(module.original_program)
    output_registers = lower_output_declarations(module.original_program, classical)
    hidden_registers=set()
    allocations=[]
    if classical:
        prepare_subroutine_scope(module.original_program)
        hidden_registers=lower_runtime_subroutines(module.original_program)
        mark_runtime_ranges(module.original_program)
        allocations=lower_arrays(module.original_program)
        mark_runtime_ranges(module.original_program)
        lower_for_transfers(module.original_program)
        resolve_integer_scopes(module.original_program)
        hidden_registers|=lower_boolean_measurements(module.original_program)
    if classical:
        runtime_names={node.identifier.name for node in nodes(module.original_program,True)
                   if isinstance(node,ast.ClassicalDeclaration) and isinstance(node.type,(ast.BitType,)+RUNTIME_SCALAR_TYPES)}
        def runtime(value):
            return any(hasattr(item,"_quantum_array") or isinstance(item,ast.Identifier) and item.name in runtime_names for item in nodes(value))
        integer_names={node.identifier.name for node in module.original_program.statements
                       if isinstance(node,ast.ClassicalDeclaration) and isinstance(node.type,RUNTIME_SCALAR_TYPES)}
        quantum_names={node.qubit.name for node in nodes(module.original_program,True) if isinstance(node,ast.QubitDeclaration)}
        quantum_names.update(node.target.name for node in nodes(module.original_program,True) if isinstance(node,ast.AliasStatement))
        for node in nodes(module.original_program,True):
            if isinstance(node,ast.ForInLoop) and node.identifier.name in integer_names:
                raise error_at(node, 'Loop variables cannot yet shadow runtime integer variables.')
            index=(node.indices if isinstance(node,ast.IndexedIdentifier) else node.index if isinstance(node,ast.IndexExpression) else None)
            indexed_name=node.name.name if isinstance(node,ast.IndexedIdentifier) else node.collection.name if isinstance(node,ast.IndexExpression) and isinstance(node.collection,ast.Identifier) else None
            if index is not None and runtime(index) and indexed_name not in quantum_names:
                raise error_at(node, 'Runtime register indices are not yet supported by the circuit importer.')
            if isinstance(node,(ast.QubitDeclaration,ast.BitType)) and node.size is not None and runtime(node.size):
                raise error_at(node, 'Runtime register sizes are not yet supported by the circuit importer.')
            if isinstance(node,ast.AliasStatement) and runtime(node.value):
                raise error_at(node, 'Classical aliases are not yet supported by the circuit importer.')
            control=node.set_declaration if isinstance(node,ast.ForInLoop) else None
            if control is not None and runtime(control) and not getattr(node,'_quantum_runtime_for',False):
                raise error_at(node, 'Runtime loops require control flow not yet supported by the circuit importer.')
            if isinstance(node,ast.FunctionCall) and node.name.name not in ('popcount','rotl','rotr') and node.name.name not in NUMERIC_FUNCTIONS and runtime(node.arguments):
                raise error_at(node, 'Runtime function arguments are not yet supported by the circuit importer.')
            targets=(node.qubits if isinstance(node,(ast.QuantumGate,ast.QuantumPhase,ast.QuantumReset,ast.QuantumBarrier)) else
                     node.qubit if isinstance(node,ast.QuantumMeasurement) else None)
            if targets is not None and runtime(targets) and isinstance(node,ast.QuantumBarrier):
                raise error_at(node, 'Runtime quantum targets are not yet supported by the circuit importer.')
    if published_u and not str(module.original_program.version).startswith('3'):
        raise error_at(module.original_program, 'The published OpenQASM 3 U convention requires an OpenQASM 3 program.')
    # PyQASM recognizes built-in includes but does not resolve arbitrary files.
    # Reject these before compilation, rather than pretend their content ran.
    for node in nodes(module.original_program,True):
        if classical and isinstance(node, ast.ClassicalDeclaration):
            if not isinstance(node.type, (ast.BitType,ast.ArrayType)+RUNTIME_SCALAR_TYPES):
                raise error_at(node, 'Classical circuit import supports bit registers, integer/Boolean, float32/64, angle variables and compile-time arrays; other classical declarations are not yet supported.')
        if isinstance(node, ast.Include) and node.filename not in ('stdgates.inc', 'qelib1.inc'):
            raise error_at(node, 'Only stdgates.inc and qelib1.inc includes are supported.')
    for node in nodes(module.original_program):
        if getattr(node, 'annotations', None):
            raise error_at(node, 'Annotated operations require semantics the editor does not support.')
    # Preserve primitive gates: generic decomposition may preserve a unitary
    # only up to global phase. The calculator exposes exact state amplitudes.
    defined = {n.name.name for n in nodes(module.original_program) if isinstance(n, ast.QuantumGateDefinition)}
    primitives = {n.name.name for n in nodes(module.original_program) if isinstance(n, ast.QuantumGate)} - defined
    if not classical:lower_numerical_transfers(module.original_program)
    unroll_preserving_phase(module, primitives, preserve_branches=classical)
    statements = module.unrolled_ast.statements
    if classical:
        return classical_circuit(statements, published_u, hidden_registers, output_registers, allocations)
    registers, count = {}, 0
    budget_origin = None
    for statement in statements:
        if isinstance(statement, ast.QubitDeclaration):
            size = 1 if statement.size is None else statement.size.value
            registers[statement.qubit.name] = (count, size)
            count += size
            if budget_origin is None and count > 25:
                budget_origin = statement
    if not 1 <= count <= 25:
        raise error_at(budget_origin,'The circuit editor currently supports 1–25 qubits.')

    def wire(value):
        if isinstance(value, ast.Identifier):
            start, size = registers[value.name]
            if size != 1:
                raise ValueError('A register operation was not expanded by the compiler.')
            return start
        if not isinstance(value, ast.IndexedIdentifier) or len(value.indices) != 1 or len(value.indices[0]) != 1:
            raise ValueError('Unresolved qubit reference.')
        start, size = registers[value.name.name]
        index = value.indices[0][0].value
        if not isinstance(index, int) or not 0 <= index < size:
            raise ValueError('Qubit index is outside its register.')
        return start + index

    steps = []
    for statement in statements:
        with diagnostic_context(statement):
            if isinstance(statement, (ast.Include, ast.QubitDeclaration, ast.QuantumBarrier)):
                continue
            if isinstance(statement, ast.ClassicalDeclaration):
                if not isinstance(statement.type, ast.BitType) or statement.init_expression is not None:
                    raise ValueError('Unresolved classical state remains after compilation.')
                continue
            angle = ''
            if isinstance(statement, ast.QuantumGate):
                if statement.duration is not None:
                    raise ValueError('Timed gates are not supported.')
                steps.extend(gate_steps(statement, wire, published_u))
                if len(steps) > 512:
                    raise error_at(statement,'The compiled circuit exceeds the editor limit of 512 steps.')
                continue
            elif isinstance(statement, ast.QuantumPhase):
                if statement.modifiers:
                    if (len(statement.modifiers) != 1 or statement.modifiers[0].modifier != ast.GateModifierName.ctrl
                            or statement.modifiers[0].argument.value != len(statement.qubits)):
                        raise ValueError('Unresolved controlled global phase.')
                    wires = [wire(q) for q in statement.qubits]
                    if len(wires) not in (1,2) or len(set(wires)) != len(wires):
                        raise ValueError('Controlled global phase currently supports one or two distinct controls.')
                    gate, angle = ('P' if len(wires)==1 else 'CP'), number(statement.argument)
                else:
                    gate, angle, wires = 'GPhase', number(statement.argument), [0]
            elif isinstance(statement, ast.QuantumReset):
                gate, wires = 'Reset', [wire(statement.qubits)]
            elif isinstance(statement, ast.QuantumMeasurementStatement):
                gate, wires = 'Measure', [wire(statement.measure.qubit)]
            else:
                raise error_at(statement,'The editor cannot represent ' + type(statement).__name__ +
                                 '. Runtime classical feedback, timing and pulse programs require a richer execution model.')
            steps.append({'Gate': gate, 'Angle': angle, 'Wires': wires})
            if len(steps) > 512:
                raise error_at(statement,'The compiled circuit exceeds the editor limit of 512 steps.')
    return {'Version': 1, 'Qubits': count, 'Steps': steps}


def classical_indices(value, registers):
    if isinstance(value,ast.Identifier):
        start,size=registers[value.name];return list(range(start,start+size))
    if not isinstance(value,ast.IndexExpression) or not isinstance(value.collection,ast.Identifier):
        raise ValueError('Expected a classical register or slice.')
    start,size=registers[value.collection.name];index=value.index
    if isinstance(index,ast.DiscreteSet):
        selected=[item.value for item in index.values]
    elif isinstance(index,list) and len(index)==1:
        item=index[0]
        if isinstance(item,ast.RangeDefinition):
            first=0 if item.start is None else item.start.value
            last=size-1 if item.end is None else item.end.value
            step=1 if item.step is None else item.step.value
            if not step or any(type(x) is not int for x in (first,last,step)) or not 0<=first<size or not 0<=last<size:
                raise ValueError('Invalid classical slice bounds.')
            selected=list(range(first,last+(1 if step>0 else -1),step))
        else:
            selected=[item.value]
    else:
        raise ValueError('Expected one classical index or slice.')
    if not selected or any(type(x) is not int or not 0<=x<size for x in selected):
        raise ValueError('Classical index is outside its register.')
    return [start+x for x in selected]


def classical_expression(value, registers, expected_width=None, variables=None, integer_only=False, numeric_variables=None):
    if contains_numeric(value,numeric_variables or {}):
        return lower_numeric(value,numeric_variables or {},
            lambda node:classical_expression(node,registers,variables=variables,integer_only=True,numeric_variables=numeric_variables),
            lambda node:classical_expression(node,registers,variables=variables,numeric_variables=numeric_variables),
            'Integer' if integer_only else 'Bits',expected_width)
    variables=variables or {}
    operations={'&':'And','|':'Or','^':'Xor','<<':'ShiftLeft','>>':'ShiftRight',
                '==':'Equal','!=':'NotEqual','<':'Less','<=':'LessEqual','>':'Greater','>=':'GreaterEqual',
                '&&':'And','||':'Or'}
    comparisons={'==','!=','<','<=','>','>='}
    def boolean_value(node):
        return (isinstance(node,ast.Cast) and isinstance(node.type,ast.BoolType) or
                isinstance(node,ast.BinaryExpression) and node.op.name in comparisons|{'&&','||'} or
                isinstance(node,ast.UnaryExpression) and node.op.name=='!')
    def width(node):
        if isinstance(node,ast.Concatenation):
            left,right=width(node.lhs),width(node.rhs)
            if left is None or right is None:raise ValueError('Concatenation requires explicitly sized bit operands.')
            if left+right>64:raise ValueError('Concatenation exceeds 64 bits.')
            return left+right
        if isinstance(node,ast.Identifier) and node.name in variables:
            raise ValueError("Convert integer variables explicitly with bool(...) or bit[n](...) before using them as bits.")
        if isinstance(node,ast.Cast) and isinstance(node.type,ast.BoolType):return 1
        if isinstance(node,ast.Cast) and isinstance(node.type,ast.BitType):return node.type.size.value
        if isinstance(node,(ast.Identifier,ast.IndexExpression)):return len(classical_indices(node,registers))
        if isinstance(node,ast.BitstringLiteral):return node.width
        if isinstance(node,ast.BooleanLiteral):return 1
        if isinstance(node,ast.UnaryExpression):return 1 if node.op.name=='!' else width(node.expression)
        if isinstance(node,ast.FunctionCall) and node.name.name in ('popcount','rotl','rotr'):
            if len(node.arguments)!=(1 if node.name.name=='popcount' else 2):raise ValueError('Wrong number of bit-function arguments.')
            return 64 if node.name.name=='popcount' else width(node.arguments[0])
        if isinstance(node,ast.BinaryExpression):
            if node.op.name in comparisons or node.op.name in ('&&','||'):return 1
            return width(node.lhs) or width(node.rhs)
        return None
    count=0
    arithmetic={'+':'Add','-':'Subtract','*':'Multiply','/':'Divide','%':'Remainder','**':'Power'}
    def integer_value(node):
        return (hasattr(node,'_quantum_array') or getattr(node,'_quantum_boolean_value',False) or isinstance(node,ast.Identifier) and node.name in variables or
                isinstance(node,ast.Cast) and isinstance(node.type,(ast.IntType,ast.UintType)) or
                isinstance(node,ast.BinaryExpression) and node.op.name in arithmetic or
                isinstance(node,ast.UnaryExpression) and node.op.name=='-')
    integer_type=integer_expression_type
    def bound(depth):
        nonlocal count
        count+=1
        if count>512 or depth>=32:raise ValueError('Classical expressions exceed 512 nodes or 32 levels.')
    def integer(node,depth):
        bound(depth)
        if contains_numeric(node,numeric_variables or {}):
            return lower_numeric(node,numeric_variables or {},lambda item:integer(item,depth+1),lambda item:build(item,None,depth+1)[0],mode='Integer')
        if hasattr(node,'_quantum_array'):
            info=node._quantum_array
            if hasattr(node,'_quantum_view_axis'):return dict(Kind='IntegerViewExtent',Signedness='Unsigned',Width=0,View=view_document(node._quantum_array_view,lambda index:integer(index,depth+2)),ViewAxis=node._quantum_view_axis)
            if getattr(node,'_quantum_array_extent',False):return dict(Kind='IntegerArrayExtent',Signedness='Signed',Width=0,Selection=array_selection(node,lambda index:integer(index,depth+2)))
            if info['kind'] not in ('Signed','Unsigned'):raise ValueError('Cast numeric array elements explicitly to integers.')
            return dict(Kind='IntegerArrayElement',Signedness=info['kind'],Width=info['width'],Selection=array_selection(node,lambda index:integer(index,depth+2)))

        if isinstance(node,ast.Cast) and isinstance(node.type,ast.BoolType):
            child,size=build(node,None,depth+1)
            if size!=1:raise ValueError('Boolean values require one bit.')
            return {'Kind':'IntegerFromBits','Signedness':'Unsigned','Width':1,'Left':child}
        if isinstance(node,ast.Identifier) and node.name in variables:
            slot,sign,size=variables[node.name]
            return {'Kind':'IntegerVariable','Slot':slot,'Signedness':sign,'Width':size}
        if isinstance(node,(ast.IntegerLiteral,ast.BooleanLiteral)):
            value=int(node.value) if isinstance(node,ast.BooleanLiteral) else node.value
            if type(value) is not int or not -(1<<63)<=value<(1<<64):raise ValueError('Integer literal exceeds 64 bits.')
            return {'Kind':'IntegerConstant','Signedness':'Signed' if value<(1<<63) else 'Unsigned','Width':0,'Value':str(value&((1<<64)-1))}
        if isinstance(node,ast.Cast) and isinstance(node.type,(ast.IntType,ast.UintType)):
            size=0 if node.type.size is None else node.type.size.value;storage=size or 64
            if type(size) is not int or not 0<=size<=64:raise ValueError('Invalid integer cast width.')
            sign='Signed' if isinstance(node.type,ast.IntType) else 'Unsigned'
            boolean=boolean_value(node.argument)
            if boolean:
                # Booleans convert numerically (true -> +1), unlike bit-vector
                # reinterpretation. Count the intermediate unsigned one-bit node.
                bound(depth+1)
                child,child_width=build(node.argument,1,depth+2)
                if child_width!=1:raise ValueError('Boolean conversion requires one bit.')
                return {'Kind':'IntegerCast','Signedness':sign,'Width':size,'Left':{
                    'Kind':'IntegerFromBits','Signedness':'Unsigned','Width':1,'Left':child}}
            if isinstance(node.argument,(ast.Identifier,ast.IndexExpression)) and not integer_value(node.argument):
                bits=classical_indices(node.argument,registers)
                if len(bits)!=storage:raise ValueError('Bit-to-integer casts require matching widths.')
                return {'Kind':'IntegerRead','Signedness':sign,'Width':size,'Bits':bits}
            if isinstance(node.argument,ast.BitstringLiteral):
                if node.argument.width!=storage:raise ValueError('Bit-to-integer casts require matching widths.')
                return {'Kind':'IntegerConstant','Signedness':sign,'Width':size,'Value':str(node.argument.value)}
            if not integer_value(node.argument) and not isinstance(node.argument,(ast.IntegerLiteral,ast.BooleanLiteral)):
                child,child_width=build(node.argument,storage,depth+1)
                if child_width!=storage:raise ValueError('Bit-to-integer casts require matching widths.')
                return {'Kind':'IntegerFromBits','Signedness':sign,'Width':size,'Left':child}
            return {'Kind':'IntegerCast','Signedness':sign,'Width':size,'Left':integer(node.argument,depth+1)}
        if isinstance(node,ast.UnaryExpression) and node.op.name=='-':
            if isinstance(node.expression,ast.IntegerLiteral):
                magnitude=node.expression.value
                if type(magnitude) is not int or not 0<=magnitude<=(1<<63):raise ValueError('Negative literals must fit signed 64 bits.')
                return {'Kind':'IntegerConstant','Signedness':'Signed','Width':0,'Value':str((-magnitude)&((1<<64)-1))}
            return {'Kind':'IntegerBinary','Operator':'Subtract','Left':integer(ast.IntegerLiteral(0),depth+1),'Right':integer(node.expression,depth+1)}
        if isinstance(node,ast.BinaryExpression) and node.op.name in arithmetic:
            return {'Kind':'IntegerBinary','Operator':arithmetic[node.op.name],'Left':integer(node.lhs,depth+1),'Right':integer(node.rhs,depth+1)}
        raise ValueError('Cast bit operands explicitly before integer arithmetic.')
    def build(node,hint=None,depth=0):
        bound(depth)
        if isinstance(node,ast.Concatenation):
            size=width(node)
            left,lw=build(node.lhs,None,depth+4)
            right,rw=build(node.rhs,None,depth+5)
            if lw+rw!=size:raise ValueError('Inconsistent concatenation operand widths.')
            if left['Kind']==right['Kind']=='Read':
                return {'Kind':'Read','Bits':left['Bits']+right['Bits']},size
            # Register index order: the left sequence occupies the low indices.
            # Reuse existing widening/shift/or nodes rather than a new protocol.
            for extra in (1,2,3,1,2,3,4,2):bound(depth+extra)
            def widen(value,bits):
                return {'Kind':'IntegerBits','Left':{'Kind':'IntegerCast','Signedness':'Unsigned','Width':size,
                    'Left':{'Kind':'IntegerFromBits','Signedness':'Unsigned','Width':bits,'Left':value}}}
            shifted={'Kind':'Binary','Operator':'ShiftLeft','Left':widen(right,rw),
                'Right':{'Kind':'Constant','Width':size,'Value':str(lw)}}
            return {'Kind':'Binary','Operator':'Or','Left':widen(left,lw),'Right':shifted},size
        if isinstance(node,ast.Cast) and isinstance(node.type,ast.BoolType):
            # Expand into the existing comparison model; count the added zero.
            bound(depth+1)
            if integer_value(node.argument):
                return {'Kind':'IntegerCompare','Operator':'NotEqual','Left':integer(node.argument,depth+1),'Right':{'Kind':'IntegerConstant','Signedness':'Signed','Width':0,'Value':'0'}},1
            child,size=build(node.argument,None,depth+1)
            if getattr(node,'_quantum_implicit_boolean',False) and size!=1 and not (isinstance(node.argument,ast.IntegerLiteral) or isinstance(node.argument,ast.FunctionCall) and node.argument.name.name=='popcount'):
                raise ValueError('Convert bit expressions explicitly with bool(...) before Boolean assignment.')
            return {'Kind':'Binary','Operator':'NotEqual','Left':child,'Right':{'Kind':'Constant','Width':size,'Value':'0'}},1
        if isinstance(node,ast.Cast) and isinstance(node.type,ast.BitType):
            size=node.type.size.value
            if boolean_value(node.argument) or isinstance(node.argument,ast.BooleanLiteral):
                # OpenQASM permits bool -> bit[1], preserving false/true as 0/1.
                # The runtime already stores predicates as one-bit expressions.
                if type(size) is not int or size!=1:raise ValueError('Boolean-to-bit casts require one bit.')
                child,width_=build(node.argument,None,depth+1)
                if width_!=1:raise ValueError('Boolean values require one bit.')
                return child,1
            child=integer(node.argument,depth+1)
            if type(size) is not int or not 1<=size<=64 or child.get('Width')!=size:raise ValueError('Integer-to-bit casts require equal explicit widths.')
            return {'Kind':'IntegerBits','Left':child},size
        if isinstance(node,ast.BinaryExpression) and node.op.name in comparisons and (integer_value(node.lhs) or integer_value(node.rhs)):
            return {'Kind':'IntegerCompare','Operator':operations[node.op.name],'Left':integer(node.lhs,depth+1),'Right':integer(node.rhs,depth+1)},1
        if isinstance(node,(ast.Identifier,ast.IndexExpression)):
            if hasattr(node,'_quantum_array') or (isinstance(node,ast.Identifier) and node.name in variables):
                raise ValueError("Convert integer variables explicitly with bool(...) or bit[n](...) before using them as bits.")
            bits=classical_indices(node,registers);return {'Kind':'Read','Bits':bits},len(bits)
        if isinstance(node,(ast.IntegerLiteral,ast.BooleanLiteral,ast.BitstringLiteral)):
            value=int(node.value);size=width(node) or hint or max(1,value.bit_length())
            if not 1<=size<=64 or not 0<=value<(1<<size):raise ValueError('Classical constant does not fit its width.')
            return {'Kind':'Constant','Width':size,'Value':str(value)},size
        if isinstance(node,ast.FunctionCall) and node.name.name in ('popcount','rotl','rotr'):
            name=node.name.name
            if len(node.arguments)!=(1 if name=='popcount' else 2):raise ValueError('Wrong number of bit-function arguments.')
            operand,size=build(node.arguments[0],None if name=='popcount' else hint,depth+1)
            if name=='popcount':return {'Kind':'PopulationCount','Left':operand},64
            distance=node.arguments[1]
            if isinstance(distance,ast.IntegerLiteral):
                if not -(1<<63)<=distance.value<(1<<63):raise ValueError('Rotation distance must fit signed 64 bits.')
                encoded,dw=build(ast.IntegerLiteral(distance.value&((1<<64)-1)),64,depth+1);signed='Signed'
            elif (isinstance(distance,ast.Cast) and isinstance(distance.type,(ast.IntType,ast.UintType)) and
                  isinstance(distance.argument,(ast.Identifier,ast.IndexExpression,ast.BitstringLiteral)) and not integer_value(distance.argument)):
                encoded,dw=build(distance.argument,None,depth+1)
                if distance.type.size.value!=dw:raise ValueError('Bit-to-integer casts require matching widths.')
                signed='Signed' if isinstance(distance.type,ast.IntType) else 'Unsigned'
            elif integer_value(distance):
                # The bit-rotation engine consumes a bit pattern plus sign.
                # Explicitly size the value without changing its numeric value.
                bound(depth+1);bound(depth+2)
                child=integer(distance,depth+3);signed,_=integer_type(child)
                encoded={'Kind':'IntegerBits','Left':{'Kind':'IntegerCast','Signedness':signed,'Width':64,'Left':child}}
            elif isinstance(distance,ast.FunctionCall) and distance.name.name=='popcount':
                encoded,dw=build(distance,None,depth+1);signed='Unsigned'
            else:raise ValueError('Rotation distance requires an integer expression, popcount, or an explicit integer cast.')
            return {'Kind':'Rotate','RotationDirection':'Left' if name=='rotl' else 'Right','DistanceInterpretation':signed,'Left':operand,'Right':encoded},size
        if isinstance(node,ast.UnaryExpression) and node.op.name in ('~','!'):
            operand,size=build(node.expression,hint,depth+1)
            if node.op.name=='!' and size!=1:raise ValueError('Logical negation requires a one-bit value.')
            return {'Kind':'Complement','Left':operand},size
        if isinstance(node,ast.BinaryExpression) and node.op.name in operations:
            op=node.op.name;shift=op in ('<<','>>');logical=op in ('&&','||')
            size=1 if logical else width(node.lhs) or (None if shift else width(node.rhs)) or (None if op in comparisons else hint)
            left,lw=build(node.lhs,size,depth+1)
            if shift and integer_value(node.rhs):
                # Standard OpenQASM shift counts are unsigned integers. Keep
                # their full value: narrowing to the left width could turn an
                # out-of-range shift (zero result) into a nonzero shift.
                bound(depth+1);bound(depth+2)
                child=integer(node.rhs,depth+3)
                sign,_=integer_type(child)
                if sign!='Unsigned':raise ValueError('Shift distance requires an unsigned integer.')
                right={'Kind':'IntegerBits','Left':{'Kind':'IntegerCast','Signedness':'Unsigned','Width':64,'Left':child}}
                rw=64
            else:
                right,rw=build(node.rhs,None if shift else lw,depth+1)
            if (not shift and lw!=rw) or (logical and lw!=1):raise ValueError('Classical operands have incompatible widths.')
            return {'Kind':'Logical' if logical else 'Binary','Operator':operations[op],'Left':left,'Right':right},1 if op in comparisons else lw
        raise ValueError('Unsupported classical bit expression: '+type(node).__name__)
    if integer_only:return integer(value,0)
    result,size=build(value,expected_width)
    if expected_width is not None and size!=expected_width:raise ValueError('Classical assignment or condition width mismatch.')
    return result


def integer_expression_type(node):
    """The integer type retained by native expression evaluation."""
    if node['Kind']=='IntegerBinary':
        operands=[integer_expression_type(node[key]) for key in ('Left','Right')]
        return ('Unsigned' if any(sign=='Unsigned' and (size or 64)==64 for sign,size in operands) else 'Signed'),0
    if node['Kind'] in ('IntegerCompare','NumericCompare'):return 'Signed',0
    if node['Kind'] in ('AngleBits','AngleRatio'):
        real=node['RealLeft']
        while 'Width' not in real:real=real['Left']
        return 'Unsigned',real['Width']
    return node['Signedness'],node['Width']


def classical_circuit(statements, published_u, hidden_registers=None, output_registers=None, allocations=None):
    hidden_registers=hidden_registers or set()
    quantum, classical, named = {}, {}, []
    variables, declarations = {}, []
    inferred_ranges=set()
    numeric_variables,numeric_declarations={},[]
    nq = nc = 0
    storage_overflow = None
    variable_overflow = None
    declarations_in_order=list(nodes(statements))
    # Allocate generated bits last so original register indices do not move.
    declarations_in_order.sort(key=lambda n:isinstance(n,ast.ClassicalDeclaration) and n.identifier.name in hidden_registers)
    for statement in declarations_in_order:
        if isinstance(statement, ast.QubitDeclaration):
            size = 1 if statement.size is None else statement.size.value
            quantum[statement.qubit.name] = (nq, size)
            nq += size
            if storage_overflow is None and not 0 <= nq <= 25:
                storage_overflow = statement
        elif isinstance(statement, ast.ClassicalDeclaration):
            if isinstance(statement.type,NUMERIC_TYPES):
                name=statement.identifier.name;size=statement.type.size.value;kind='Float' if isinstance(statement.type,ast.FloatType) else 'Angle'
                if name in numeric_variables:
                    if numeric_variables[name][1:]!=(kind,size):raise error_at(statement,'Inconsistent repeated numeric declaration.')
                    continue
                validate_variable_name(statement, name)
                if len(variables) + len(numeric_variables) == 4096:
                    variable_overflow = statement
                numeric_variables[name]=(len(numeric_variables),kind,size)
                numeric_declarations.append({'Name':name,'NumericKind':kind,'Width':size})
                continue
            if isinstance(statement.type,(ast.IntType,ast.UintType)):
                name=statement.identifier.name;size=statement.type.size.value
                sign='Signed' if isinstance(statement.type,ast.IntType) else 'Unsigned'
                validate_variable_name(statement, name)
                if name in variables:
                    if variables[name][1:]!=(sign,size):raise error_at(statement,'Inconsistent repeated integer declaration.')
                    continue
                if len(variables)>=4096:raise error_at(statement,'Excessive integer declarations.')
                if getattr(statement,'_quantum_range_capture',False):inferred_ranges.add(name)
                if len(variables) + len(numeric_variables) == 4096:
                    variable_overflow = statement
                variables[name]=(len(variables),sign,size)
                declarations.append({'Name':name,'Signedness':sign,'Width':size})
                continue
            if not isinstance(statement.type, ast.BitType) or statement.init_expression is not None:
                raise error_at(statement,'Unresolved classical initialization after compilation.')
            size = 1 if statement.type.size is None else statement.type.size.value
            if type(size) is not int or size < 1:
                raise error_at(statement,'Classical registers need a positive integer size.')
            name = statement.identifier.name
            classical[name] = (nc, size)
            named.append({'Name': name, 'Size': size})
            nc += size
            if storage_overflow is None and not 0 <= nc <= 64:
                storage_overflow = statement
    if not 0 <= nq <= 25 or not 0 <= nc <= 64:
        raise error_at(storage_overflow,'Classical circuits support 0–25 qubits and up to 64 classical bits.')

    if variable_overflow is not None:raise error_at(variable_overflow,'Use at most 4096 variable slots.')
    def classical_value(value,registers,expected_width=None,variables=variables,integer_only=False):
        return classical_expression(value,registers,expected_width,variables,integer_only,numeric_variables)
    def condition_value(statement,condition):
        with diagnostic_context(statement):
            return classical_value(condition,classical,1,variables)
    def numeric(value,target_float_width=64):
        return lower_numeric(value,numeric_variables,
            lambda node:classical_expression(node,classical,variables=variables,integer_only=True,numeric_variables=numeric_variables),
            lambda node:classical_expression(node,classical,variables=variables,numeric_variables=numeric_variables),target_float_width=target_float_width)
    def reference(value, registers, whole=False):
        if isinstance(value, ast.Identifier):
            start, size = registers[value.name]
            if whole:
                return start, size
            if size != 1:
                raise ValueError('Register operation was not expanded by the compiler.')
            return start
        if isinstance(value, ast.IndexedIdentifier):
            name, indices = value.name.name, value.indices
            if len(indices) != 1:
                raise ValueError('Unresolved register index.')
            indices = indices[0]
        elif isinstance(value, ast.IndexExpression) and isinstance(value.collection, ast.Identifier):
            name, indices = value.collection.name, value.index
        else:
            raise ValueError('Unresolved register reference.')
        if not isinstance(indices, list) or len(indices) != 1 or not isinstance(indices[0], ast.IntegerLiteral):
            raise ValueError('Expected one literal register index.')
        start, size = registers[name]
        index = indices[0].value
        if type(index) is not int or not 0 <= index < size:
            raise ValueError('Register index is outside its declaration.')
        return (start+index, 1) if whole else start+index

    count = 0
    version = 17 if any(info.get('copies') for info in allocations) else 16 if any(info.get('views') for info in allocations) else 15 if allocations else 13 if numeric_declarations else 5 if declarations else 2
    def expression_version(node):
        if not isinstance(node,dict):return 3
        if node.get('Kind') in ('NumericCast','AngleRatio','AngleBits','NumericCompare','TypedConstant','Variable','Cast','Function','Scale','Bits','TypedInteger'):return 13
        return max(6 if node.get('Kind')=='IntegerFromBits' else 4 if node.get('Kind')=='Logical' or node.get('Kind','').startswith('Integer') else 3,
                   expression_version(node.get('Left')),expression_version(node.get('Right')))
    def lower(body, depth=0):
        nonlocal count,version
        result = []
        def append(step):
            nonlocal count,version
            context=getattr(statement,'_quantum_wire_targets',None)
            if context is not None:
                with diagnostic_context(statement):
                    by_wire={reference(ast.IndexedIdentifier(name=ast.Identifier(name),indices=[[ast.IntegerLiteral(index)]]),quantum):target for (name,index),target in context.items()}
                    chosen=[]
                    for wire in step.get('Wires',[]):
                        if wire not in by_wire:raise error_at(statement,'Lowered gate lost its runtime wire mapping.')
                        target=by_wire[wire]
                        chosen.append({'Candidates':[reference(value,quantum) for value in target['Candidates']],
                                       'Index':classical_value(target['Index'],classical,variables=variables,integer_only=True)})
                    span=statement.span
                    step['WireTargets']=chosen
                    step['WireSource']='OpenQASM:'+str(getattr(span,'start_line',0))+':'+str((getattr(span,'start_column',0) or 0)+1)
                    step['Wires']=list(range(len(chosen)));version=max(version,14)
            if 'ClassicalValue' in step:version=max(version,expression_version(step['ClassicalValue']))
            if 'IntegerValue' in step:version=max(version,expression_version(step['IntegerValue']))
            count += 1
            if count > 512:
                raise error_at(statement,'Classical circuits support at most 512 total operations.')
            result.append(step)
        for statement in body:
            if isinstance(statement,WireReferenceCheck):
                version=max(version,18)
                with diagnostic_context(statement):
                    span=statement.span
                    append(dict(Kind='CheckWireReferences',WireSource='OpenQASM:'+str(getattr(span,'start_line',0))+':'+str((getattr(span,'start_column',0) or 0)+1),
                        WireTargets=[dict(Candidates=[reference(value,quantum) for value in target['Candidates']],Index=classical_value(target['Index'],classical,integer_only=True)) for target in statement.targets]))
                continue
            if isinstance(statement,ArrayCopyStatement):
                version=max(version,17)
                with diagnostic_context(statement):
                    append(dict(Kind='CopyArray',ArrayCopy=dict(Destination=view_document(statement.destination,lambda value:classical_value(value,classical,integer_only=True)),Sources=[view_document(view,lambda value:classical_value(value,classical,integer_only=True)) for view in statement.sources])))
                continue
            if isinstance(statement,ArrayReferenceCheck):
                version=max(version,16)
                with diagnostic_context(statement):
                    append(dict(Kind='CheckArrayReferences',ArrayReferences=[dict(View=view_document(view,lambda value:classical_value(value,classical,integer_only=True)),Shape=shape) for view,shape in zip(statement.views,statement.shapes)]))
                continue
            if isinstance(statement, (ast.Include, ast.QuantumBarrier)):
                continue
            if isinstance(statement,ast.ClassicalDeclaration) and isinstance(statement.type,NUMERIC_TYPES):
                if getattr(statement,'_quantum_scoped',False):append({'Kind':'ClearNumeric','VariableSlot':numeric_variables[statement.identifier.name][0]})
                continue
            if isinstance(statement,ast.ClassicalDeclaration) and isinstance(statement.type,(ast.IntType,ast.UintType)):
                if getattr(statement,'_quantum_scoped',False) and not getattr(statement,'_quantum_for_binding',False):append({'Kind':'ClearInteger','VariableSlot':variables[statement.identifier.name][0]})
                continue
            if isinstance(statement, (ast.QubitDeclaration, ast.ClassicalDeclaration)):
                if depth:
                    raise error_at(statement,'Register declarations inside runtime branches are not supported.')
                continue
            if isinstance(statement, ast.ClassicalAssignment):
                with diagnostic_context(statement):
                    if hasattr(statement.lvalue,'_quantum_array'):
                        info=statement.lvalue._quantum_array;target=array_selection(statement.lvalue,lambda index:classical_value(index,classical,integer_only=True))
                        if info['kind'] in ('Float','Angle'):append(dict(Kind='StoreNumeric',ArrayTarget=target,NumericValue=numeric(statement.rvalue,info['width'] if info['kind']=='Float' else 64)))
                        else:append(dict(Kind='StoreInteger',ArrayTarget=target,IntegerValue=classical_value(statement.rvalue,classical,integer_only=True)))
                        continue

                    if getattr(statement,'_quantum_clear',False):
                        append({'Kind':'ClearNumeric' if statement.lvalue.name in numeric_variables else 'ClearInteger','VariableSlot':(numeric_variables if statement.lvalue.name in numeric_variables else variables)[statement.lvalue.name][0]})
                        continue
                    if isinstance(statement.lvalue,ast.Identifier) and statement.lvalue.name in numeric_variables:
                        append({'Kind':'StoreNumeric','VariableSlot':numeric_variables[statement.lvalue.name][0],'NumericValue':numeric(statement.rvalue,numeric_variables[statement.lvalue.name][2] if numeric_variables[statement.lvalue.name][1]=='Float' else 64)})
                        continue
                    if isinstance(statement.lvalue,ast.Identifier) and statement.lvalue.name in variables:
                        name=statement.lvalue.name
                        value=classical_value(statement.rvalue,classical,variables=variables,integer_only=True)
                        if name in inferred_ranges:
                            slot=variables[name][0];sign,width=integer_expression_type(value)
                            variables[name]=(slot,sign,width)
                            declarations[slot].update(Signedness=sign,Width=width)
                            inferred_ranges.remove(name)
                        append({'Kind':'StoreInteger','VariableSlot':variables[name][0],'IntegerValue':value})
                        continue
                    targets=classical_indices(statement.lvalue,classical)
                    if len(set(targets))!=len(targets):raise ValueError('Assignment targets must be distinct.')
                    append({'Kind':'Assign','Wires':targets,'ClassicalValue':classical_value(statement.rvalue,classical,len(targets),variables)})
            elif isinstance(statement,ast.EndStatement):
                version=max(version,9)
                append({'Kind':'End'})
            elif isinstance(statement,(ast.BreakStatement,ast.ContinueStatement)):
                version=max(version,8)
                append({'Kind':'Break' if isinstance(statement,ast.BreakStatement) else 'Continue'})
            elif isinstance(statement, ast.WhileLoop):
                if depth >= 32:raise error_at(statement,'Classical circuits support at most 32 nested blocks.')
                version=max(version,7)
                append({'Kind':'While','ClassicalValue':condition_value(statement,statement.while_condition),
                        'WhenTrue':lower(statement.block,depth+1)})
            elif isinstance(statement,ast.ForInLoop):
                if depth>=32:raise error_at(statement,'Classical circuits support at most 32 nested blocks.')
                version=max(version,10);bounds=statement.set_declaration
                with diagnostic_context(statement):
                    range_doc={key:classical_value(value,classical,variables=variables,integer_only=True)
                               for key,value in [('Start',bounds.start),('Stop',bounds.end),('Step',bounds.step)]}
                append({'Kind':'ForRange','VariableSlot':variables[statement.identifier.name][0],
                        'Range':range_doc,
                        'WhenTrue':lower(statement.block,depth+1)})
            elif isinstance(statement, ast.BranchingStatement):
                if depth >= 32:
                    raise error_at(statement,'Classical circuits support at most 32 nested branches.')
                condition = statement.condition
                simple = (isinstance(condition,(ast.Identifier,ast.IndexExpression)) or
                          isinstance(condition,ast.UnaryExpression) and condition.op.name=='!' or
                          isinstance(condition,ast.BinaryExpression) and condition.op.name in ('==','!=') and isinstance(condition.rhs,ast.IntegerLiteral))
                simple=simple and not any(isinstance(item,ast.Identifier) and item.name in variables for item in nodes(condition)) and not contains_numeric(condition,numeric_variables)
                if not simple:
                    append({'Kind':'ExpressionBranch','ClassicalValue':condition_value(statement,condition),
                            'WhenTrue':lower(statement.if_block,depth+1),'WhenFalse':lower(statement.else_block,depth+1)})
                    continue
                negate = False
                if isinstance(condition, ast.BinaryExpression) and condition.op.name in ('==', '!=') and isinstance(condition.rhs, ast.IntegerLiteral):
                    target, expected = condition.lhs, condition.rhs.value
                    negate = condition.op.name == '!='
                elif isinstance(condition, ast.UnaryExpression) and condition.op.name == '!':
                    target, expected = condition.expression, 0
                else:
                    target, expected = condition, 1
                try:
                    start, size = reference(target, classical, whole=True)
                except ValueError:
                    append({'Kind':'ExpressionBranch','ClassicalValue':condition_value(statement,condition),
                            'WhenTrue':lower(statement.if_block,depth+1),'WhenFalse':lower(statement.else_block,depth+1)})
                    continue
                if not isinstance(condition, ast.BinaryExpression) and size != 1:
                    raise error_at(statement,'Whole-register truth conditions require an explicit comparison.')
                if type(expected) is not int or not 0 <= expected < (1 << size):
                    raise error_at(statement,'Condition constant is outside its register range.')
                yes, no = lower(statement.if_block, depth+1), lower(statement.else_block, depth+1)
                if negate:
                    yes, no = no, yes
                append({'Kind': 'Branch', 'Mask': str(((1 << size)-1) << start), 'Value': str(expected << start), 'WhenTrue': yes, 'WhenFalse': no})
            elif isinstance(statement, ast.QuantumMeasurementStatement):
                with diagnostic_context(statement):
                    wire = reference(statement.measure.qubit, quantum)
                    if statement.target is None:
                        append({'Kind': 'Channel', 'Expression': 'phase_damping(1)', 'Wires': [wire]})
                    else:
                        append({'Kind': 'Measure', 'Wires': [wire], 'ClassicalBit': reference(statement.target, classical)})
            elif isinstance(statement, ast.QuantumReset):
                with diagnostic_context(statement):
                    append({'Kind': 'Reset', 'Wires': [reference(statement.qubits, quantum)]})
            elif isinstance(statement, ast.QuantumGate):
                if getattr(statement,'_quantum_wire_preflight',False):
                    identity='I'
                    for _ in range(len(statement.qubits)-1):identity='kron(I,'+identity+')'
                    append({'Kind':'Gate','Expression':identity,'Wires':[reference(value,quantum) for value in statement.qubits]})
                    continue
                if statement.duration is not None:
                    raise error_at(statement,'Timed gates are not supported.')
                if hasattr(statement,'_quantum_runtime_angle') or hasattr(statement,'_quantum_runtime_gate'):
                    def lower_angle(value):
                        nonlocal version
                        if value['Kind']=='Numeric':version=max(version,13);return numeric(value['Value'])
                        if value['Kind']=='Integer':return {'Kind':'Integer','IntegerValue':classical_value(value['IntegerValue'],classical,None,variables,True)}
                        if value['Kind']=='Constant':return {'Kind':'Constant','ValueBits':value['ValueBits']}
                        return {'Kind':'Binary','Operator':value['Operator'],'Left':lower_angle(value['Left']),'Right':lower_angle(value['Right'])}
                    try:
                        if hasattr(statement,'_quantum_runtime_gate'):
                            value=statement._quantum_runtime_gate
                            node={'Gate':'PublishedU' if published_u and value['PublishedU'] else value['Gate'],
                                  'Controls':value['Controls'],'ControlState':value['ControlState'],
                                  'Parameters':[lower_angle(parameter) for parameter in value['Parameters']],
                                  'Power':classical_value(value['Power'],classical,None,variables,True)}
                            version=max(version,12)
                            append({'Kind':'ParameterGate','ParameterGate':node,'Wires':[reference(q,quantum) for q in statement.qubits]})
                            continue
                        angle=lower_angle(statement._quantum_runtime_angle)
                    except ValueError as error:
                        raise error_at(statement,str(error)) from error
                    version=max(version,11)
                    append({'Kind':'Rotation','Axis':statement.name.name[-1].upper(),'Angle':angle,'Wires':[reference(statement.qubits[0],quantum)]})
                    continue
                for step in gate_steps(statement, lambda q: reference(q, quantum), published_u):
                    name, angle = step['Gate'], step['Angle']
                    expression = '(exp(i*('+angle+'))*I)' if name == 'GPhase' else name+('('+angle+')' if angle else '')
                    append({'Kind': 'Gate', 'Expression': expression, 'Wires': step['Wires']})
            elif isinstance(statement, ast.QuantumPhase) and not statement.modifiers:
                with diagnostic_context(statement):
                    append({'Kind': 'Gate', 'Expression': '(exp(i*('+number(statement.argument)+'))*I)', 'Wires': [0]})
            else:
                raise error_at(statement,'Classical circuit import cannot yet represent '+type(statement).__name__+'.')
        return result
    steps=lower(statements)
    visible_bits=[bit for name,(start,size) in classical.items()
                  if name not in hidden_registers and (output_registers is None or name in output_registers)
                  for bit in range(start,start+size)]
    result={'Version': version, 'Qubits': nq, 'Registers': named, 'OutputBits': list(reversed(visible_bits)), 'Steps': steps}
    if declarations or version>=6:result['Variables']=declarations
    if version>=13:result['NumericVariables']=numeric_declarations
    if allocations or version>=15:result['Arrays']=array_declarations(allocations,variables,numeric_variables)
    if version>=7:result['LoopConditionBudget']=1000000
    return result


if __name__ == '__main__':
    # Redirected Windows streams otherwise inherit the local code page, while
    # the GUI consumes UTF-8. Keep diagnostics readable in every locale.
    sys.stdout.reconfigure(encoding='utf-8')
    sys.stderr.reconfigure(encoding='utf-8', errors='backslashreplace')
    try:
        from qasm_import_request import import_request
        result = import_request(sys.argv[1:], sys.stdin.buffer, convert)
        sys.stdout.write(json.dumps(result))
    except Exception as error:
        sys.stderr.write(str(error)[:4096] + '\n')
        sys.exit(1)

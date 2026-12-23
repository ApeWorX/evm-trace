import json

import pytest

from evm_trace.vmtrace import IncompleteTraceError, VMTrace, from_rpc_response, to_trace_frames

ROOT = "0x0000000000000000000000000000000000001001"
TARGET = "0x0000000000000000000000000000000000001002"
OTHER_TARGET = "0x0000000000000000000000000000000000001003"


def decode(code, ops):
    trace = from_rpc_response(
        json.dumps(
            {"result": {"trace": [], "vmTrace": {"code": code, "ops": ops}, "stateDiff": None}}
        ).encode()
    )
    assert isinstance(trace, VMTrace)
    return trace


def operation(pc, push=(), *, mem=None, sub=None, executed=True):
    return {
        "pc": pc,
        "cost": 3,
        "ex": {"used": 100, "push": list(push), "mem": mem, "store": None} if executed else None,
        "sub": sub,
    }


def stop():
    return {**operation(0), "op": "STOP"}


def sstore(value):
    """Operations writing `value` to slot 1."""
    write = {**operation(0), "op": "SSTORE"}
    write["ex"]["store"] = {"key": "0x1", "val": value}
    pushes = [{**operation(0, [item]), "op": "PUSH1"} for item in (value, "0x1")]
    return [*pushes, write]


def call(opcode, target, child_ops, result="0x1"):
    """Operations calling `target`, with dirty upper address bits and no calldata or output."""
    dirty_target = f"0xff{'00' * 11}{target[2:]}"
    zeros = ["0x0"] * (5 if opcode in ("CALL", "CALLCODE") else 4)
    pushes = [{**operation(0, [value]), "op": "PUSH32"} for value in (*zeros, dirty_target, "0xff")]
    child = {"code": "0x", "ops": [*child_ops, stop()]}
    return [*pushes, {**operation(0, [result], sub=child), "op": opcode}]


def test_vmtrace_decodes_without_erigon_extensions():
    trace = decode(
        "0x600160020100",
        [operation(0, ["0x1"]), operation(2, ["0x2"]), operation(4, ["0x3"]), operation(5)],
    )
    frames = list(to_trace_frames(trace))
    assert [frame.op for frame in frames] == ["PUSH1", "PUSH1", "ADD", "STOP"]
    assert [frame.stack for frame in frames] == [[], [1], [1, 2], [3]]


@pytest.mark.parametrize(
    "opcode,arguments,push,expected",
    [
        ("5c", [0], ["0x2a"], [7, 42]),
        ("5d", [42, 0], [], [7]),
        ("49", [0], ["0x0"], [7, 0]),
        ("5e", [1, 0, 32], [], [7]),
        ("1e", [1], ["0xff"], [7, 255]),
    ],
)
def test_to_trace_frames_stack_effects(opcode, arguments, push, expected):
    values = [7, *arguments]
    code = "".join(f"60{value:02x}" for value in values) + opcode + "00"
    ops = [operation(2 * i, [hex(value)]) for i, value in enumerate(values)]
    ops.extend([operation(2 * len(values), push), operation(2 * len(values) + 1)])
    assert list(to_trace_frames(decode("0x" + code, ops)))[-1].stack == expected


@pytest.mark.parametrize("copy_memory", [True, False])
def test_vmtrace_memory_reads_and_mcopy_without_deltas(copy_memory):
    # MSTORE8(0, 0xaa); MLOAD(64); POP; MCOPY(32, 0, 1); STOP.
    ops = [
        operation(0, ["0xaa"]),
        operation(2, ["0x0"]),
        operation(4, mem={"off": 0, "data": "0xaa"}),
        operation(5, ["0x40"]),
        operation(7, ["0x0"]),
        operation(8),
        operation(9, ["0x1"]),
        operation(11, ["0x0"]),
        operation(13, ["0x20"]),
        operation(15),
        operation(16),
    ]
    trace = decode("0x60aa600053604051506001600060205e00", ops)
    # Snapshot immediately: memoryview mode intentionally exposes mutable memory.
    frames = [
        (frame.op, frame.stack, bytes(frame.memory))
        for frame in to_trace_frames(trace, copy_memory=copy_memory)
    ]
    assert frames[2][2] == b""  # Before MSTORE8's expansion.
    assert frames[4][2] == b"\xaa" + bytes(31)  # Before MLOAD expands it again.
    assert frames[5][2] == b"\xaa" + bytes(95)
    assert frames[-1][2] == b"\xaa" + bytes(31) + b"\xaa" + bytes(63)
    assert frames[-1][1] == []


@pytest.mark.parametrize("root", [ROOT, ""], ids=["root_address", "no_root_address"])
@pytest.mark.parametrize("opcode", ["CALL", "CALLCODE", "DELEGATECALL", "STATICCALL"])
def test_vmtrace_call_context(opcode, root):
    trace = decode("0x", [*call(opcode, TARGET, sstore("0x2")), stop()])
    *_, child_stop, parent_stop = to_trace_frames(trace, address=root)
    shares_storage = opcode in ("CALLCODE", "DELEGATECALL")
    assert child_stop.depth == 2
    assert child_stop.address.lower() == (root if shares_storage else TARGET)
    assert parent_stop.storage == ({1: 2} if shares_storage else {})


@pytest.mark.parametrize(
    "outer,inner,middle_storage,root_storage",
    [
        ("DELEGATECALL", "DELEGATECALL", {1: 2}, {1: 2}),
        ("DELEGATECALL", "CALLCODE", {1: 2}, {1: 2}),
        ("CALL", "DELEGATECALL", {1: 2}, {}),
        ("DELEGATECALL", "CALL", {}, {}),
    ],
)
def test_to_trace_frames_nested_call_storage(outer, inner, middle_storage, root_storage):
    middle = call(inner, OTHER_TARGET, sstore("0x2"))
    trace = decode("0x", [*call(outer, TARGET, middle), stop()])
    *_, middle_stop, root_stop = to_trace_frames(trace, address=ROOT)
    assert (middle_stop.depth, middle_stop.storage) == (2, middle_storage)
    assert (root_stop.depth, root_stop.storage) == (1, root_storage)


@pytest.mark.parametrize(
    "first,second,second_target,expected",
    [
        ("CALL", "CALL", TARGET, {1: 2}),
        ("CALL", "CALL", OTHER_TARGET, {}),
        ("CALL", "STATICCALL", TARGET, {1: 2}),
        ("CALL", "STATICCALL", OTHER_TARGET, {}),
        ("CALL", "DELEGATECALL", TARGET, {}),
        ("DELEGATECALL", "CALL", TARGET, {}),
        ("DELEGATECALL", "DELEGATECALL", OTHER_TARGET, {1: 2}),
        ("CALLCODE", "CALLCODE", OTHER_TARGET, {1: 2}),
        ("STATICCALL", "CALL", TARGET, {}),
    ],
)
def test_to_trace_frames_sibling_call_storage(first, second, second_target, expected):
    ops = [*call(first, TARGET, sstore("0x2")), *call(second, second_target, []), stop()]
    *_, sibling_stop, _ = to_trace_frames(decode("0x", ops), address=ROOT)
    assert sibling_stop.depth == 2
    assert sibling_stop.storage == expected


@pytest.mark.parametrize("opcode", ["CALL", "CALLCODE", "DELEGATECALL"])
def test_to_trace_frames_reverted_call_storage(opcode):
    # The nested call succeeds, but its write is undone with the call that contains it.
    reverted = [*sstore("0x3"), *call("DELEGATECALL", OTHER_TARGET, sstore("0x4"))]
    ops = [
        *call(opcode, TARGET, sstore("0x2")),
        *call(opcode, TARGET, reverted, result="0x0"),
        *call(opcode, TARGET, []),
        stop(),
    ]
    *_, last_child_stop, _ = to_trace_frames(decode("0x", ops), address=ROOT)
    assert last_child_stop.depth == 2
    assert last_child_stop.storage == {1: 2}


def test_vmtrace_failed_opcode_does_not_read_missing_stack():
    assert [
        frame.op for frame in to_trace_frames(decode("0xf1", [operation(0, executed=False)]))
    ] == ["CALL"]


def test_vmtrace_null_and_block_results():
    raw = {
        "result": [
            {"trace": [], "vmTrace": None, "stateDiff": None},
            {"trace": [], "vmTrace": {"code": "0x", "ops": []}, "stateDiff": None},
        ]
    }
    traces = from_rpc_response(json.dumps(raw).encode())
    assert isinstance(traces, list)
    assert [list(to_trace_frames(trace)) for trace in traces] == [[], []]


def test_live_reth_missing_call_result_is_reported(reth_trace_cases):
    trace = from_rpc_response(json.dumps({"result": reth_trace_cases["call"]["parity"]}).encode())
    assert isinstance(trace, VMTrace)
    with pytest.raises(IncompleteTraceError, match="missing CALL result push"):
        list(to_trace_frames(trace))


@pytest.mark.parametrize("push", [["0x1", "0x2", "0x1"], ["0x1", "0x2"], ["0x1"], None])
def test_dup_replays_from_stack_across_client_encodings(push):
    # Nethermind traces the two existing operands, Erigon/Besu/Reth also the duplicate.
    ops = [operation(0, ["0x1"]), operation(2, ["0x2"]), operation(4), operation(5)]
    ops[2]["ex"]["push"] = push
    assert list(to_trace_frames(decode("0x600160028100", ops)))[-1].stack == [1, 2, 1]


@pytest.mark.parametrize(
    "name",
    [
        "mstore",
        "mload_expansion",
        "sha3_expansion",
        "return_expansion",
        "revert_expansion",
        "log0",
        "log2",
        "mcopy",
        "transient",
        "blobhash",
        "push0_dup_swap",
        "storage",
        "sload_existing",
    ],
)
def test_vmtrace_instruction_and_stack_fields_match_reth(name, reth_trace_cases):
    case = reth_trace_cases[name]
    trace = from_rpc_response(json.dumps({"result": case["parity"]}).encode())
    assert isinstance(trace, VMTrace)
    frames = list(to_trace_frames(trace))
    expected = case["geth"]["structLogs"]
    assert len(frames) == len(expected)
    for vm_frame, geth in zip(frames, expected, strict=True):
        assert (vm_frame.pc, vm_frame.op, vm_frame.depth, vm_frame.stack) == (
            geth["pc"],
            geth["op"],
            geth["depth"],
            [int(value, 16) for value in geth["stack"]],
        )


@pytest.mark.parametrize(
    "code,expected", [("0x20", "KECCAK256"), ("0x44", "DIFFICULTY"), ("0xfe", "INVALID")]
)
def test_recovered_opcode_names(code, expected):
    trace = decode(code, [operation(0, executed=False)])
    assert [frame.op for frame in to_trace_frames(trace)] == [expected]


@pytest.mark.parametrize("opcode", ["SHA3", "PREVRANDAO", "STOP"])
def test_explicit_opcode_name_without_bytecode(opcode):
    trace = decode("0x", [{**operation(0, executed=False), "op": opcode}])
    assert [frame.op for frame in to_trace_frames(trace)] == [opcode]


@pytest.mark.parametrize("program_counter", [0, 3])
def test_missing_bytecode_cannot_recover_opcode(program_counter):
    trace = decode("0x", [operation(program_counter)])
    with pytest.raises(IncompleteTraceError, match="missing bytecode"):
        next(to_trace_frames(trace))


def test_missing_nested_bytecode_is_reported():
    child = {"code": "0x", "ops": [operation(0)]}
    ops = [
        operation(0, ["0x0"]),
        operation(1, ["0x0"]),
        operation(2, ["0x0"]),
        operation(3, ["0x1"], sub=child),
    ]
    with pytest.raises(IncompleteTraceError, match="missing bytecode"):
        list(to_trace_frames(decode("0x5f5f5ff0", ops)))


@pytest.mark.parametrize("code,stop_pc", [("0x6001", 2), ("0x61", 3)])
def test_implicit_stop_after_known_code(code, stop_pc):
    trace = decode(code, [operation(0, ["0x1"]), operation(stop_pc)])
    frames = list(to_trace_frames(trace))
    assert frames[-1].op == "STOP"
    assert frames[-1].stack == [1]


def test_negative_program_counter_is_rejected():
    with pytest.raises(ValueError, match="negative program counter"):
        list(to_trace_frames(decode("0x00", [operation(-1)])))


@pytest.mark.parametrize(
    "opcode", ["CALL", "CALLCODE", "DELEGATECALL", "STATICCALL", "CREATE", "CREATE2"]
)
@pytest.mark.parametrize("push", [None, []])
def test_missing_call_or_create_result(opcode, push):
    op = {**operation(0), "op": opcode}
    op["ex"]["push"] = push
    with pytest.raises(IncompleteTraceError, match=f"missing {opcode} result push"):
        list(to_trace_frames(decode("0x", [op])))

"""FTMSController.pause() during the 3-2-1 start countdown.

Verified on a KS-AP-ZF3 started with its remote: PAUSE is rejected (80 08 05 02)
during the countdown, and the belt then starts and keeps running.
"""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

import pytest

from walkingpad_controller import FTMSController, WalkingPadController
from walkingpad_controller.const import BeltState, FTMSOpcode
from walkingpad_controller.ftms import _CPResult

from test_ftms_followups import _answering_link
from test_ftms_stop import FRAME_GAP, PAUSE, STOP, Pad, treadmill_frame

START = (FTMSOpcode.START_OR_RESUME, b"")


def run(pad: Pad, main):
    async def wrapper():
        try:
            return await main()
        finally:
            for t in pad._tasks:
                t.cancel()

    return asyncio.run(wrapper())


def countdown_pad(*, pause_before_stop: bool = True, unlocked: bool = False) -> Pad:
    """First PAUSE rejected; the belt moves a moment later; second one works."""
    pad = Pad(pause_before_stop=pause_before_stop, speed=0.0)
    pad.c._supplement_unlocked = unlocked
    pad.results[PAUSE] = [False, True]
    idle = [] if unlocked else [0.0]
    pad.pause_frames = [[*idle, 1.0, 1.0], [0.5, 0.0]]
    return pad


@pytest.mark.parametrize("unlocked", [False, True])
@pytest.mark.parametrize("pause_before_stop", [False, True])
def test_pause_in_countdown_halts_the_belt_once_it_moves(pause_before_stop, unlocked) -> None:
    pad = countdown_pad(pause_before_stop=pause_before_stop, unlocked=unlocked)
    assert run(pad, pad.c.pause) is True
    assert pad.sent == [PAUSE, PAUSE]
    assert pad.speed_at_send[1] == 1.0


def test_pause_halts_our_own_start_in_the_countdown() -> None:
    pad = countdown_pad()

    async def main():
        start = asyncio.create_task(pad.c.start())
        await asyncio.sleep(0.03)
        paused = await pad.c.pause()
        return await start, paused

    assert run(pad, main) == (False, True)
    assert pad.sent == [START, PAUSE, PAUSE]


def test_countdown_of_a_resume_is_not_taken_for_paused() -> None:
    # STARTED arrives only at the end of the countdown, so the pad still looks
    # paused when PAUSE is rejected.
    pad = countdown_pad()
    pad.c._paused = True
    pad.c._status.belt_state = BeltState.PAUSED
    assert run(pad, pad.c.pause) is True
    assert pad.sent == [PAUSE, PAUSE]


@pytest.mark.parametrize("paused", [False, True])
def test_rejected_at_rest_reports_whether_the_pad_is_paused(paused) -> None:
    pad = Pad(pause_before_stop=True, speed=0.0)
    pad.c._paused = paused
    pad.on_pause = []
    pad.results[PAUSE] = [False]
    assert run(pad, pad.c.pause) is paused
    assert pad.sent == [PAUSE]


def test_acknowledged_pause_returns_at_once() -> None:
    pad = Pad(pause_before_stop=True)
    pad.c._countdown_grace = 5.0
    assert run(pad, lambda: asyncio.wait_for(pad.c.pause(), 0.5)) is True
    assert pad.sent == [PAUSE]


@pytest.mark.parametrize("preamble", [False, True])
def test_unanswered_pause_is_not_repeated(preamble) -> None:
    # No answer: as before, success only on the pre-amble path.
    pad = Pad(pause_before_stop=False)
    pad.c._capabilities.has_vendor_preamble = preamble
    pad.results[PAUSE] = [_CPResult.TIMEOUT]  # type: ignore[list-item]
    pad.on_pause = []  # the belt keeps running
    assert run(pad, pad.c.pause) is preamble
    assert pad.sent == [PAUSE]
    assert pad.c._pausing is False  # so a speed change needs no START


def test_second_rejection_gives_up(caplog) -> None:
    pad = countdown_pad()
    pad.results[PAUSE] = [False, False]
    with caplog.at_level(logging.WARNING):
        assert run(pad, pad.c.pause) is False
    assert pad.sent == [PAUSE, PAUSE]
    assert "may be running" in caplog.text


def test_disconnect_while_watching(caplog) -> None:
    pad = Pad(pause_before_stop=True, speed=0.0)
    pad.on_pause = []
    pad.results[PAUSE] = [False]

    async def main():
        task = asyncio.create_task(pad.c.pause())
        await asyncio.sleep(0.03)
        pad.drop_link()
        return await asyncio.wait_for(task, 0.1)

    with caplog.at_level(logging.WARNING):
        assert run(pad, main) is False
    assert pad.sent == [PAUSE]
    assert "connection lost after PAUSE" in caplog.text


@pytest.mark.parametrize("command", ["start", "set_speed", "set_target_speed"])
def test_newer_start_or_speed_is_not_paused(command) -> None:
    pad = Pad(pause_before_stop=True, speed=0.0)
    pad.on_pause = []
    pad.results[PAUSE] = [False]

    async def main():
        pause = asyncio.create_task(pad.c.pause())
        await asyncio.sleep(0.03)
        args = () if command == "start" else (2.0,)
        newer = asyncio.create_task(getattr(pad.c, command)(*args))
        assert await asyncio.wait_for(pause, 0.1) is False
        pad.c._on_treadmill_data(0, treadmill_frame(1.0))
        return await asyncio.wait_for(newer, 0.5)

    assert run(pad, main) is True
    assert pad.sent.count(PAUSE) == 1


def test_newer_stop_and_the_pause_both_halt_the_belt() -> None:
    pad = Pad(pause_before_stop=True, speed=0.0)
    pad.results[PAUSE] = [False, False, True, False]
    pad.results[STOP] = [False, True]
    pad.pause_frames = [[], [0.0], [0.5, 0.0]]
    pad.stop_frames = [[1.0, 1.0]]

    async def main():
        pause = asyncio.create_task(pad.c.pause())
        await asyncio.sleep(0.03)
        stop = asyncio.create_task(pad.c.stop())
        return await pause, await stop

    assert run(pad, main) == (True, True)
    assert pad.sent == [PAUSE, PAUSE, STOP, PAUSE, PAUSE, STOP]


@pytest.mark.parametrize("newer", ["pause", "stop"])
@pytest.mark.parametrize(
    "failure", [_CPResult.NOT_SENT, _CPResult.TIMEOUT, _CPResult.REJECTED, "cancelled"]
)
def test_failed_newer_halt_does_not_end_the_watch(newer, failure) -> None:
    # Nobody would halt the belt at the end of the countdown otherwise.
    pad = Pad(pause_before_stop=False, speed=0.0)
    pad.on_pause = []
    result = None if failure == "cancelled" else failure
    pad.results[PAUSE] = [False, True] if newer == "stop" else [False, result, True]
    pad.results[STOP] = [result]
    pad.c._session_end_grace = 0.01
    # A missing ack counts as success here, but doesn't prove a halt.
    pad.c._capabilities.has_vendor_preamble = failure is _CPResult.TIMEOUT
    write = pad.c._write_and_wait

    async def never_answered(opcode, params, timeout, **kwargs):
        answer = await write(opcode, params, timeout, **kwargs)
        if failure == "cancelled" and len(pad.sent) == 2:
            await asyncio.Event().wait()
        return answer

    pad.c._write_and_wait = never_answered  # type: ignore[method-assign]

    async def main():
        pause = asyncio.create_task(pad.c.pause())
        await asyncio.sleep(0.01)
        other = asyncio.create_task(getattr(pad.c, newer)())
        await asyncio.sleep(0.02)
        if failure == "cancelled":
            other.cancel()
            with pytest.raises(asyncio.CancelledError):
                await other
        assert not pause.done()
        pad.c._on_treadmill_data(0, treadmill_frame(1.0))
        halted = await asyncio.wait_for(pause, 0.1)
        await asyncio.wait([other], timeout=0.1)
        return halted

    assert run(pad, main) is True
    # Exactly one repeat, also with two pauses watching.
    assert pad.sent == [PAUSE, PAUSE if newer == "pause" else STOP, PAUSE]


@pytest.mark.parametrize("newer", ["pause", "stop"])
def test_successful_newer_halt_ends_the_watch(newer) -> None:
    pad = Pad(pause_before_stop=False, speed=0.0)
    pad.on_pause = []
    pad.results[PAUSE] = [False, True]

    async def main():
        pause = asyncio.create_task(pad.c.pause())
        await asyncio.sleep(0.01)
        assert await getattr(pad.c, newer)() is True
        return await asyncio.wait_for(pause, 0.1)

    assert run(pad, main) is True
    assert len(pad.sent) == 2


def test_pause_during_a_running_stop_still_ends_at_rest() -> None:
    # stop() has the lock and watches the countdown; both pause the moving belt.
    pad = Pad(pause_before_stop=True, speed=0.0)
    pad.results[PAUSE] = [False, False, True, False]
    pad.results[STOP] = [False, True]
    pad.pause_frames = [[0.0], [], [0.5, 0.0], []]
    pad.stop_frames = [[0.0, 0.0, 1.0]]

    async def main():
        stop = asyncio.create_task(pad.c.stop())
        await asyncio.sleep(FRAME_GAP * 2)
        pause = asyncio.create_task(pad.c.pause())
        return await stop, await pause

    stopped, _ = run(pad, main)
    assert stopped is True
    assert pad.c.status.speed == 0.0
    assert pad.sent[-1] == STOP


def test_speed_zero_pauses_in_the_countdown_too() -> None:
    pad = countdown_pad()
    wp = WalkingPadController.__new__(WalkingPadController)
    wp._ftms = pad.c
    wp._wilink = wp._sperax = None
    assert run(pad, lambda: wp.set_speed(0)) is True
    assert pad.sent == [PAUSE, PAUSE]


def test_real_answer_in_the_countdown() -> None:
    """Same over the Control Point, with the Z3's answer 80 08 05 02."""
    c = FTMSController()
    c._connected = c._has_control = True
    c._countdown_grace = 0.3
    writes: list[bytes] = []

    async def write_gatt_char(uuid, data, response=True):
        writes.append(bytes(data))
        code = 0x05 if len(writes) == 1 else 0x01
        loop = asyncio.get_running_loop()
        loop.call_soon(
            c._on_control_point_response, 0, bytearray([0x80, 0x08, code, 0x02])
        )
        if len(writes) == 1:
            loop.call_later(0.05, c._on_treadmill_data, 0, treadmill_frame(1.0))

    c._client = SimpleNamespace(  # type: ignore[assignment]
        is_connected=True, write_gatt_char=write_gatt_char
    )
    assert asyncio.run(c.pause()) is True
    assert writes == [b"\x08\x02", b"\x08\x02"]


def test_on_watch_is_called_once_the_pause_was_rejected() -> None:
    pad = countdown_pad()
    calls: list[list] = []
    assert run(pad, lambda: pad.c.pause(lambda: calls.append(list(pad.sent)))) is True
    assert calls == [[PAUSE]]  # after the first PAUSE, before the repeat
    assert pad.sent == [PAUSE, PAUSE]


@pytest.mark.parametrize("result", [_CPResult.ACK, _CPResult.TIMEOUT, _CPResult.NOT_SENT])
def test_on_watch_is_not_called_without_a_rejection(result) -> None:
    pad = Pad(pause_before_stop=True)
    pad.results[PAUSE] = [result]
    calls: list[None] = []
    run(pad, lambda: pad.c.pause(lambda: calls.append(None)))
    assert calls == []


def test_start_sent_from_on_watch_takes_over() -> None:
    # What a caller with its own command lock does: release it in on_watch.
    pad = Pad(pause_before_stop=True, speed=0.0)
    pad.on_pause = []
    pad.results[PAUSE] = [False]

    async def main():
        released = asyncio.Event()
        pause = asyncio.create_task(pad.c.pause(released.set))
        await asyncio.wait_for(released.wait(), 0.1)
        start = asyncio.create_task(pad.c.start())
        assert await asyncio.wait_for(pause, 0.1) is False
        pad.c._on_treadmill_data(0, treadmill_frame(1.0))
        return await asyncio.wait_for(start, 0.5)

    assert run(pad, main) is True
    assert pad.sent == [PAUSE, START]


def test_controller_hands_on_watch_to_ftms() -> None:
    controller = WalkingPadController.__new__(WalkingPadController)
    controller._ftms = countdown_pad().c
    calls: list[None] = []
    assert asyncio.run(controller.pause(lambda: calls.append(None))) is True
    assert calls == [None]


@pytest.mark.parametrize("event", ["before the ack", "after the ack", "missing"])
def test_speed_during_the_repeated_pause_starts_the_belt_again(event) -> None:
    # The belt still reports speed while the repeat awaits its ack. Sending
    # only SET_TARGET_SPEED then would reach a belt that is paused.
    pad = countdown_pad()
    pad.pause_frames[1] = [0.8] * 20  # still running down all along
    write = pad.c._write_and_wait

    async def slow_repeat(opcode, params, timeout, **kwargs):
        result = await write(opcode, params, timeout, **kwargs)
        if pad.sent.count(PAUSE) == 2 and pad.sent[-1] == PAUSE:
            await asyncio.sleep(0.05)
            if event == "before the ack":
                paused()
            elif event == "after the ack":
                asyncio.get_running_loop().call_later(0.01, paused)
        return result

    def paused():
        pad.c._on_machine_status(0, bytearray([0x02, 0x02]))

    pad.c._write_and_wait = slow_repeat  # type: ignore[method-assign]
    pad.c._machine_status_first_event_seen = True

    async def main():
        pause = asyncio.create_task(pad.c.pause())
        while pad.sent.count(PAUSE) < 2:
            await asyncio.sleep(0.005)
        speed = asyncio.create_task(pad.c.set_speed(2.0))
        assert await asyncio.wait_for(pause, 0.5) is True
        return await asyncio.wait_for(speed, 0.5)

    assert run(pad, main) is True
    assert [opcode for opcode, _ in pad.sent] == [
        FTMSOpcode.STOP_OR_PAUSE,
        FTMSOpcode.STOP_OR_PAUSE,
        FTMSOpcode.START_OR_RESUME,
        FTMSOpcode.SET_TARGET_SPEED,
    ]


def _cp(opcode: int, result: int) -> bytearray:
    return bytearray([0x80, opcode, result])


@pytest.mark.parametrize(
    ("answer", "opcodes"),
    [
        # The belt runs down: only a START gets it going again.
        ("late ack", [0x08, 0x07, 0x02]),
        ("late rejection", [0x08, 0x02]),
        ("none, and the belt keeps running", [0x08, 0x02]),
        ("rejected just before the cancellation", [0x08, 0x02]),
        # The belt already runs down from the first one.
        ("late rejection of a second pause", [0x08, 0x08, 0x07, 0x02]),
    ],
)
def test_speed_after_a_cancelled_pause_on_a_moving_belt(answer, opcodes) -> None:
    c = FTMSController()
    answers = {0x07: 0x01, 0x02: 0x01}
    writes = _answering_link(
        c,
        lambda data: [(0.005, _cp(data[0], answers[data[0]]))] if data[0] in answers else [],
    )
    c._status.speed = 2.0
    c._standstill_timeout = 0.02

    async def main():
        if "second" in answer:
            first = asyncio.create_task(c.pause())
            await asyncio.sleep(0.01)
            c._on_control_point_response(0, _cp(0x08, 0x01))
            assert await first is True
        pause = asyncio.create_task(c.pause())
        await asyncio.sleep(0.01)  # the PAUSE is out, its answer isn't here yet
        if "just before" in answer:
            c._on_control_point_response(0, _cp(0x08, 0x04))
        pause.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pause
        if answer.startswith("late"):
            code = 0x01 if answer == "late ack" else 0x04
            c._on_control_point_response(0, _cp(0x08, code))
        if answer.startswith("none"):
            await asyncio.sleep(0.03)
            c._on_treadmill_data(0, treadmill_frame(2.0))
        speed = asyncio.create_task(c.set_speed(3.0))
        await asyncio.sleep(0.03)
        c._on_treadmill_data(0, treadmill_frame(1.0))
        return await asyncio.wait_for(speed, 0.5)

    assert asyncio.run(main()) is True
    assert [w[0] for w in writes] == opcodes


def test_ack_of_an_earlier_pause_does_not_end_the_watch() -> None:
    # The belt halted, the remote started a new countdown, and only then the
    # first PAUSE is acknowledged and the second one rejected.
    c = FTMSController()
    codes = [0x01, 0x04, 0x01]
    writes = _answering_link(c, lambda data: [(0.02, _cp(data[0], codes.pop(0)))])

    async def main():
        pauses = [asyncio.create_task(c.pause()) for _ in range(2)]
        await asyncio.sleep(0.06)
        assert pauses[0].done() and not pauses[1].done()
        c._on_treadmill_data(0, treadmill_frame(1.0))
        return await asyncio.wait_for(asyncio.gather(*pauses), 0.5)

    assert asyncio.run(main()) == [True, True]
    assert writes == [b"\x08\x02"] * 3


def test_start_during_the_preamble_of_the_repeat_drops_it() -> None:
    c = FTMSController()
    writes = _answering_link(
        c, lambda data: [(0.005, _cp(data[0], 0x04 if data[0] == 0x08 else 0x01))]
    )
    c._capabilities.has_vendor_preamble = True
    preambles: list[asyncio.Event] = []

    async def preamble(client):
        preambles.append(asyncio.Event())
        if len(preambles) == 2:
            await preambles[-1].wait()

    c._write_vendor_preamble = preamble  # type: ignore[method-assign]

    async def main():
        pause = asyncio.create_task(c.pause())
        await asyncio.sleep(0.02)
        c._on_treadmill_data(0, treadmill_frame(1.0))
        await asyncio.sleep(0.01)
        assert len(preambles) == 2
        start = asyncio.create_task(c.start())
        await asyncio.sleep(0.01)
        preambles[1].set()
        await asyncio.sleep(0.02)
        c._on_treadmill_data(0, treadmill_frame(1.0))
        return await asyncio.wait_for(asyncio.gather(pause, start), 0.5)

    assert asyncio.run(main()) == [False, True]
    assert [w[0] for w in writes] == [0x08, 0x07]


@pytest.mark.parametrize(
    ("wait", "sent"),
    [
        (0.0, [0x08, 0x07, 0x02]),
        # Still moving long after the PAUSE: started again with the remote.
        (0.06, [0x08, 0x02]),
    ],
)
def test_speed_after_a_pause_sent_before_the_first_moving_frame(wait, sent) -> None:
    # Started with the remote: the belt moves, but the last frame said 0 km/h.
    c = FTMSController()
    writes = _answering_link(c, lambda data: [(0.005, _cp(data[0], 0x01))])
    c._standstill_timeout = 0.05

    async def main():
        assert await c.pause() is True
        await asyncio.sleep(wait)
        c._on_treadmill_data(0, treadmill_frame(0.8))  # no PAUSED event
        speed = asyncio.create_task(c.set_speed(3.0))
        await asyncio.sleep(0.02)
        c._on_treadmill_data(0, treadmill_frame(1.0))
        return await asyncio.wait_for(speed, 0.5)

    assert asyncio.run(main()) is True
    assert [w[0] for w in writes] == sent


def test_motion_before_the_repeat_is_answered_does_not_confirm_a_start() -> None:
    c = FTMSController()
    answers = [(0.005, 0x04), (0.04, 0x01), (0.005, 0x01)]

    def answer(data):
        delay, code = answers.pop(0)
        return [(delay, _cp(data[0], code))]

    writes = _answering_link(c, answer)

    async def main():
        pause = asyncio.create_task(c.pause())
        await asyncio.sleep(0.02)
        c._on_treadmill_data(0, treadmill_frame(1.0))
        await asyncio.sleep(0.01)
        assert [w[0] for w in writes] == [0x08, 0x08]  # repeat not answered yet
        start = asyncio.create_task(c.start())
        await asyncio.sleep(0.005)
        c._on_treadmill_data(0, treadmill_frame(0.8))  # running down
        await asyncio.sleep(0.06)
        assert [w[0] for w in writes] == [0x08, 0x08, 0x07]
        assert not start.done()
        c._on_treadmill_data(0, treadmill_frame(1.0))
        assert await asyncio.wait_for(start, 0.5) is True
        await asyncio.wait_for(pause, 0.5)

    asyncio.run(main())


def test_wait_for_pending_pause_waits_for_the_answer_only() -> None:
    c = FTMSController()
    controller = WalkingPadController.__new__(WalkingPadController)
    controller._ftms = c
    _answering_link(c, lambda data: [(0.02, _cp(data[0], 0x04))])
    c._countdown_grace = 0.1

    async def main():
        pause = asyncio.create_task(c.pause())
        await asyncio.sleep(0.005)
        waiting = asyncio.create_task(controller.wait_for_pending_pause())
        await asyncio.sleep(0.005)
        assert not waiting.done()
        await asyncio.wait_for(waiting, 0.05)
        assert not pause.done()  # still watching
        await controller.wait_for_pending_pause()  # nothing pending
        assert not pause.done()
        await pause

    asyncio.run(main())

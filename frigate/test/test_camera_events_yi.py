"""Protocol checks for the yi_mqtt v0.4 motion alarm."""

import itertools
import unittest

from frigate.camera_events.yi_mqtt import YiState

SNAPSHOT = (
    ("availability", b"online"),
    ("capabilities/state", b'{"protocol":1,"motion_events_write":true}'),
    ("motion_alert/state", b"ON"),
)


class TestYiState(unittest.TestCase):
    def test_snapshot_in_any_order(self):
        for first, second, third in itertools.permutations(SNAPSHOT):
            state = YiState()
            state.receive(*first)
            state.receive(*second)
            self.assertIsNone(state.motion)
            state.receive(*third)
            self.assertIs(state.motion, True)

    def test_effective_state_only(self):
        state = YiState()
        for item in SNAPSHOT:
            state.receive(*item)
        state.receive("motion_alert/state", b"ON")
        state.receive("motion/event", b"OFF:2")
        self.assertIs(state.motion, True)
        state.receive("motion_alert/state", b"OFF")
        state.receive("motion/state", b"ON")
        state.receive("motion/event", b"ON:3")
        state.receive("motion_events/set", b"ON")
        self.assertIs(state.motion, False)
        state.receive("motion_alert/state", b"")
        self.assertIsNone(state.motion)

    def test_offline_requires_fresh_snapshot(self):
        state = YiState()
        for item in SNAPSHOT:
            state.receive(*item)
        state.receive("availability", b"offline")
        self.assertIsNone(state.motion)
        state.receive(*SNAPSHOT[0])
        self.assertIsNone(state.motion)
        state.receive(*SNAPSHOT[1])
        self.assertIsNone(state.motion)
        state.receive("motion_alert/state", b"OFF")
        self.assertIs(state.motion, False)

    def test_malformed_or_old_capabilities(self):
        state = YiState()
        for item in SNAPSHOT:
            state.receive(*item)
        for payload in (
            b"",
            b"[]",
            b"\xff",
            b'{"protocol":1}',
            b'{"protocol":2,"motion_events_write":true}',
        ):
            state.receive("capabilities/state", payload)
            self.assertIsNone(state.motion)

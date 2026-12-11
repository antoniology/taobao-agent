#!/usr/bin/env python3
"""Tests for the cross-process rate gate."""

from __future__ import annotations

import asyncio
import tempfile
import time
import unittest
from pathlib import Path

from taobao_agent.errors import RateLimited
from taobao_agent.gate import RateGate


def _gate(directory: str, **kwargs) -> RateGate:
    return RateGate(Path(directory) / "rate_gate.json", **kwargs)


class TestRateGate(unittest.TestCase):
    def test_serialises_and_spaces_actions(self):
        with tempfile.TemporaryDirectory() as directory:
            gate = _gate(
                directory,
                intervals={"default": (0.2, 0.22)},
                max_per_minute=100,
                max_burst=100,
                max_wait=10,
            )

            async def run():
                start = time.monotonic()
                await asyncio.gather(
                    gate.wait("default"),
                    gate.wait("default"),
                    gate.wait("default"),
                )
                return time.monotonic() - start

            elapsed = asyncio.run(run())
            self.assertGreaterEqual(elapsed, 0.35)

    def test_block_and_resume(self):
        with tempfile.TemporaryDirectory() as directory:
            gate = _gate(
                directory,
                intervals={"default": (0, 0)},
                max_wait=0.2,
            )
            gate.block(60, "captcha")
            with self.assertRaises(RateLimited) as caught:
                asyncio.run(gate.wait("default"))
            self.assertGreater(caught.exception.retry_after or 0, 1)
            self.assertIn("captcha", str(caught.exception))

            gate.clear_block()
            asyncio.run(gate.wait("default"))

    def test_chat_open_cap(self):
        with tempfile.TemporaryDirectory() as directory:
            gate = _gate(
                directory,
                intervals={"chat_open": (0, 0)},
                max_per_minute=100,
                max_burst=100,
                max_wait=0.2,
                chat_open_limit=2,
                chat_open_cooldown=30,
            )
            asyncio.run(gate.wait("chat_open"))
            asyncio.run(gate.wait("chat_open"))
            with self.assertRaises(RateLimited) as caught:
                asyncio.run(gate.wait("chat_open"))
            self.assertGreaterEqual(caught.exception.retry_after or 0, 20)

    def test_per_minute_cap(self):
        with tempfile.TemporaryDirectory() as directory:
            gate = _gate(
                directory,
                intervals={"default": (0, 0)},
                max_per_minute=2,
                max_burst=100,
                max_wait=0.2,
            )
            asyncio.run(gate.wait("default"))
            asyncio.run(gate.wait("default"))
            with self.assertRaises(RateLimited):
                asyncio.run(gate.wait("default"))

    def test_status_reports_limits(self):
        with tempfile.TemporaryDirectory() as directory:
            gate = _gate(directory)
            status = gate.status()
            self.assertFalse(status["blocked"])
            self.assertEqual(status["limits"]["max_per_minute"], 12)
            self.assertEqual(status["limits"]["chat_open_limit"], 3)


if __name__ == "__main__":
    unittest.main(verbosity=2)

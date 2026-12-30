"""Regressão da v1.4.0 — sanfona presa em "processing" no Stealth Mode.

Em ``stealth_mode=True`` o ``AudioEngine.speak()`` retorna ``0`` sem passar por
``speaking``/``speaking_finished``; sem o reset explícito em
``BackseatController._on_brain_response`` a UI ficava animando "pensando" até o
usuário falar "pare". Estes testes cobrem o reset e garantem que o caminho
normal (com fala), o ``skip_tts`` e o barge-in continuam intactos.
"""

from __future__ import annotations

import unittest
from types import SimpleNamespace

import main as main_module


class _FakeAudio:
    def __init__(self, state: str = "processing"):
        self.state = state
        self.speak_calls: list[str] = []

    def speak(self, text, open_follow_up=True, profile_id=None):
        self.speak_calls.append(text)
        self.state = "speaking"
        return 7

    def _set_state(self, value: str) -> None:
        self.state = value


class _FakePower:
    def __init__(self, pending: bool):
        self._pending = pending
        self.armed: list[int] = []
        self.interrupted = False

    def has_unarmed_prompt(self) -> bool:
        return self._pending

    def arm_prompt_generation(self, generation: int) -> None:
        self.armed.append(generation)

    def on_interrupt(self) -> None:
        self.interrupted = True


class _FakeConfig:
    def __init__(self, stealth: bool):
        self.values = {"stealth_mode": stealth, "assistant_name": "BackseatAI", "follow_up_enabled": False}

    def get(self, key, default=None):
        return self.values.get(key, default)


def _fake_controller(stealth: bool = True, audio_state: str = "processing", pending: bool = False):
    states: list[str] = []
    notified: list[tuple] = []
    audio = _FakeAudio(state=audio_state)
    power = _FakePower(pending)
    fake = SimpleNamespace(
        audio=audio,
        power=power,
        config=_FakeConfig(stealth),
        sidebar=SimpleNamespace(show_log=lambda: None),
        update_response=SimpleNamespace(emit=lambda *a: None),
        update_state=SimpleNamespace(emit=states.append),
        notify_tray=SimpleNamespace(emit=lambda *a: notified.append(a)),
        _last_command_text="",
        _last_command_typed=False,
        _perf_metrics={},
        _print_perf=lambda *a, **k: None,
        _turn_id=0,
        _follow_up_timer=SimpleNamespace(stop=lambda: None),
    )
    return fake, states, notified


class StealthStateResetTests(unittest.TestCase):
    def test_stealth_returns_ui_to_idle(self):
        fake, states, notified = _fake_controller(stealth=True, audio_state="processing")
        main_module.BackseatController._on_brain_response(fake, "Pronto.", False)

        self.assertIn("idle", states)
        self.assertEqual(fake.audio.state, "idle")
        self.assertEqual(fake.audio.speak_calls, [])  # stealth não fala
        self.assertEqual(len(notified), 1)  # notificação da bandeja preservada

    def test_stealth_does_not_emit_idle_while_speaking(self):
        fake, states, _notified = _fake_controller(stealth=True, audio_state="speaking")
        main_module.BackseatController._on_brain_response(fake, "Pronto.", False)

        self.assertNotIn("idle", states)
        self.assertEqual(fake.audio.state, "speaking")

    def test_stealth_still_disarms_pending_power_prompt(self):
        fake, states, _notified = _fake_controller(stealth=True, pending=True)
        main_module.BackseatController._on_brain_response(fake, "Tem certeza?", False)

        self.assertEqual(fake.power.armed, [0])
        self.assertIn("idle", states)

    def test_non_stealth_still_speaks(self):
        fake, states, _notified = _fake_controller(stealth=False, audio_state="processing")
        main_module.BackseatController._on_brain_response(fake, "Olá.", False)

        self.assertEqual(fake.audio.speak_calls, ["Olá."])
        # Quem devolve a UI a idle aqui é o speaking_finished do AudioEngine.
        self.assertNotIn("idle", states)

    def test_skip_tts_path_keeps_emitting_idle(self):
        fake, states, _notified = _fake_controller(stealth=False, audio_state="processing")
        main_module.BackseatController._on_brain_response(fake, "ok", True)

        self.assertIn("idle", states)
        self.assertEqual(fake.audio.speak_calls, [])

    def test_barge_in_interrupt_still_emits_idle(self):
        fake, states, _notified = _fake_controller(stealth=True)
        main_module.BackseatController._on_interrupt_requested(fake)

        self.assertIn("idle", states)
        self.assertTrue(fake.power.interrupted)


if __name__ == "__main__":
    unittest.main()

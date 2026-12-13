from __future__ import annotations

import threading
import time
from typing import Dict

from PySide6.QtCore import QObject, Signal


class TimerManager(QObject):
    """Gerencia múltiplos timers nomeados, cronômetro e Pomodoro (tick de 1s)."""

    alert_triggered = Signal(str, str)  # (tipo, mensagem)

    def __init__(self):
        super().__init__()
        self._timers: Dict[str, Dict[str, object]] = {}
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._work_changed = threading.Event()
        self._thread = threading.Thread(target=self._tick_loop, daemon=True)

        # Cronômetro
        self._stopwatch_running = False
        self._stopwatch_elapsed = 0.0
        self._stopwatch_last = 0.0

        # Pomodoro
        self._pomodoro_active = False
        self._pomodoro_cycle = 0
        self._pomodoro_remaining = 0.0
        self._pomodoro_focus = 50
        self._pomodoro_break = 10
        self._pomodoro_cycles = 4
        self._pomodoro_on_break = False
        self._thread.start()

    # ------------------------------------------------------------------ #
    # Tickers internos
    # ------------------------------------------------------------------ #
    def _tick_loop(self) -> None:
        while not self._stop_event.is_set():
            self._work_changed.clear()
            with self._lock:
                has_timers = bool(self._timers)
            active = has_timers or self._stopwatch_running or self._pomodoro_active
            changed = self._work_changed.wait(1.0 if active else None)
            if self._stop_event.is_set():
                break
            if changed or not active:
                continue
            self._tick_timers()
            self._tick_stopwatch()
            self._tick_pomodoro()

    def _tick_timers(self) -> None:
        with self._lock:
            finished = []
            for name, t in self._timers.items():
                remaining = float(t.get("remaining", 0)) - 1.0
                t["remaining"] = max(remaining, 0.0)
                if remaining <= 0:
                    finished.append(name)
            for name in finished:
                self._timers.pop(name, None)
                self.alert_triggered.emit("timer", f"Timer '{name}' finalizado!")

    def _tick_stopwatch(self) -> None:
        if self._stopwatch_running:
            now = time.monotonic()
            self._stopwatch_elapsed += now - self._stopwatch_last
            self._stopwatch_last = now

    def _tick_pomodoro(self) -> None:
        if not self._pomodoro_active:
            return
        self._pomodoro_remaining -= 1.0
        if self._pomodoro_remaining <= 0:
            self._pomodoro_next_phase()

    def _pomodoro_next_phase(self) -> None:
        if self._pomodoro_on_break:
            self._pomodoro_on_break = False
            self._pomodoro_remaining = float(self._pomodoro_focus) * 60.0
            self.alert_triggered.emit(
                "pomodoro", f"Foco iniciado ({self._pomodoro_focus} min)"
            )
        else:
            self._pomodoro_cycle += 1
            if self._pomodoro_cycle >= self._pomodoro_cycles:
                self._pomodoro_active = False
                self.alert_triggered.emit(
                    "pomodoro", "Pomodoro concluído! Todos os ciclos terminados."
                )
                return
            self._pomodoro_on_break = True
            self._pomodoro_remaining = float(self._pomodoro_break) * 60.0
            self.alert_triggered.emit(
                "pomodoro", f"Pausa iniciada ({self._pomodoro_break} min)"
            )

    # ------------------------------------------------------------------ #
    # Timers nomeados
    # ------------------------------------------------------------------ #
    def create_timer(self, name: str, minutes: float = 0, seconds: int = 0) -> None:
        nome = (name or "timer").strip()
        try:
            min_val = float(minutes)
        except (TypeError, ValueError):
            min_val = 0.0
        try:
            sec_val = int(seconds)
        except (TypeError, ValueError):
            sec_val = 0
        total = min_val * 60.0 + float(sec_val)
        with self._lock:
            self._timers[nome] = {
                "remaining": total,
                "total": total,
            }
        self._work_changed.set()

    def list_timers(self) -> list[str]:
        with self._lock:
            lines = []
            for name, t in self._timers.items():
                rem = int(float(t.get("remaining", 0)))
                m, s = divmod(rem, 60)
                lines.append(f"{name}: {m:02d}:{s:02d}")
            return lines

    def cancel_timer(self, name: str = "todos") -> None:
        with self._lock:
            if name == "todos":
                self._timers.clear()
            else:
                self._timers.pop(name, None)
        self._work_changed.set()

    # ------------------------------------------------------------------ #
    # Cronômetro
    # ------------------------------------------------------------------ #
    def stopwatch_action(self, action: str) -> str:
        if action == "start":
            if not self._stopwatch_running:
                self._stopwatch_running = True
                self._stopwatch_last = time.monotonic()
                self._work_changed.set()
                return "Cronômetro iniciado."
            return "Cronômetro já está rodando."
        if action == "pause":
            if self._stopwatch_running:
                now = time.monotonic()
                self._stopwatch_elapsed += now - self._stopwatch_last
                self._stopwatch_running = False
                self._work_changed.set()
                return "Cronômetro pausado."
            return "Cronômetro já está parado."
        if action == "reset":
            self._stopwatch_running = False
            self._stopwatch_elapsed = 0.0
            self._stopwatch_last = time.monotonic()
            self._work_changed.set()
            return "Cronômetro resetado."
        if action == "status":
            elapsed = self._stopwatch_elapsed
            if self._stopwatch_running:
                now = time.monotonic()
                elapsed += now - self._stopwatch_last
            m, s = divmod(int(elapsed), 60)
            return f"Cronômetro: {m:02d}:{s:02d}"
        return "Ação de cronômetro inválida."

    # ------------------------------------------------------------------ #
    # Pomodoro
    # ------------------------------------------------------------------ #
    def start_pomodoro(self, focus_minutes: int = 50, break_minutes: int = 10, cycles: int = 4) -> str:
        if self._pomodoro_active:
            return "Pomodoro já está ativo."
        self._pomodoro_active = True
        self._pomodoro_on_break = False
        self._pomodoro_cycle = 0
        self._pomodoro_focus = focus_minutes
        self._pomodoro_break = break_minutes
        self._pomodoro_cycles = cycles
        self._pomodoro_remaining = float(focus_minutes) * 60.0
        self._work_changed.set()
        return (
            f"Pomodoro iniciado: {focus_minutes}min foco / "
            f"{break_minutes}min pausa ({cycles} ciclos)."
        )

    def stop_pomodoro(self) -> str:
        if not self._pomodoro_active:
            return "Nenhum Pomodoro ativo."
        self._pomodoro_active = False
        self._work_changed.set()
        return "Pomodoro parado."

    def pomodoro_status(self) -> str:
        if not self._pomodoro_active:
            return "Pomodoro inativo."
        fase = "Pausa" if self._pomodoro_on_break else "Foco"
        m, s = divmod(int(self._pomodoro_remaining), 60)
        return (
            f"Pomodoro {fase}: {m:02d}:{s:02d} "
            f"(ciclo {self._pomodoro_cycle + 1}/{self._pomodoro_cycles})"
        )

    def shutdown(self) -> None:
        self._stop_event.set()
        self._work_changed.set()
        if self._thread.is_alive():
            self._thread.join(timeout=1.5)
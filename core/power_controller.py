"""Confirmação por voz, agendamento interno e estado do controle de energia.

Threading Qt: métodos públicos podem ser chamados de threads worker (ex.: a
transcrição em ``main._process_audio_command``), mas **nenhum** QTimer, ``speak``
ou ``trigger_listening`` é tocado fora da thread do QObject. Tudo é despachado
por ``_post_ui`` (chamada direta quando já estamos na thread Qt; sinal interno
com ``Qt.QueuedConnection`` quando vem de outra thread).

Fluxo: ``request`` → fala a pergunta → ``on_prompt_completed`` (fim real do TTS)
→ cooldown anti-eco de 400 ms → escuta única de 10 s sem wake-word
(``origin="confirm"``) → ``handle_transcript`` (nunca chega ao router/Gemini) →
executa agora ou agenda timer interno. Qualquer ambiguidade/timeout/interrupção
cancela por segurança.
"""
from __future__ import annotations

import re
import threading
import time
import unicodedata
from dataclasses import dataclass

from PySide6.QtCore import QCoreApplication, QObject, Qt, QTimer, Signal, Slot

try:  # shiboken6 acompanha o PySide6; o fallback mantém o módulo importável.
    import shiboken6
except ImportError:  # pragma: no cover - PySide6 sempre traz shiboken6 junto
    shiboken6 = None


def _is_qt_object_valid(obj) -> bool:
    """``True`` enquanto o objeto C++ por trás do wrapper Python existir.

    Em thread worker o ``PowerController`` pode já ter sido destruído pelo
    fechamento do app: tocar em sinal/QTimer de um objeto C++ morto é segfault
    nativo (não é exceção Python). Sem ``shiboken6`` assume-se válido.
    """
    if shiboken6 is None:
        return True
    try:
        return bool(shiboken6.isValid(obj))
    except Exception:
        return False


CONFIRM_COOLDOWN_MS = 400
CONFIRM_TIMEOUT_DEFAULT_SECONDS = 10.0
WARN_BEFORE_SECONDS = 30
WARN_MIN_DELAY_SECONDS = 45
MAX_DELAY_SECONDS = 86400
# Teto (s) de espera pela fala "Confirmado..."/"Desligando agora." antes de
# fechar apps e despachar energia. Nunca corta a fala e nunca trava se o TTS
# falhar (o Event é sinalizado em speaking_completed/speaking_finished).
CONFIRM_SPEECH_WAIT_SECONDS = 3.5

STATE_IDLE = "IDLE"
STATE_WAITING_SPEECH = "WAITING_SPEECH"
STATE_AWAITING_ANSWER = "AWAITING_ANSWER"
STATE_EXECUTING = "EXECUTING"
STATE_SCHEDULED = "SCHEDULED"

_DEFAULT_WAKE_WORDS = (
    "backseat", "ohana", "pensar", "jarvis", "jarves", "alexa",
    "hey jarvis", "ray jarvis", "hey mycroft",
)

# YES estrito (ancorado em sim/confirmo): "ok", "beleza", "isso", "claro" e
# "manda ver" NÃO confirmam. NO é amplo por segurança.
YES_PHRASES = frozenset(
    {
        "sim",
        "sim por favor",
        "sim pode",
        "sim confirma",
        "sim confirmo",
        "confirmo",
        "pode sim",
    }
)
NO_PHRASES = frozenset(
    {
        "nao",
        "n",
        "nao obrigado",
        "nao quero",
        "nao precisa",
        "negativo",
        "cancela",
        "cancelar",
        "cancele",
        "para",
        "pare",
        "aborta",
        "abortar",
        "deixa",
        "deixa pra la",
        "melhor nao",
    }
)


def normalize_confirmation_text(text: str) -> str:
    """NFKD sem acentos, casefold, só letras/dígitos/espaços colapsados."""
    value = unicodedata.normalize("NFKD", str(text or "").casefold())
    value = "".join(ch for ch in value if unicodedata.category(ch) != "Mn")
    value = re.sub(r"[^a-z0-9\s]", " ", value)
    return re.sub(r"\s+", " ", value).strip()


def parse_confirmation(text: str, wake_words: list[str] | None = None) -> str:
    """Classifica a resposta falada como ``YES``, ``NO`` ou ``AMBIGUOUS``."""
    value = normalize_confirmation_text(text)
    if not value:
        return "AMBIGUOUS"
    raw_words = _DEFAULT_WAKE_WORDS if wake_words is None else wake_words
    words = [
        word
        for word in (normalize_confirmation_text(str(item)) for item in raw_words)
        if word
    ]
    for wake in sorted(set(words), key=len, reverse=True):
        if value == wake:
            return "AMBIGUOUS"  # só a wake-word: sem resposta
        if value.startswith(wake + " "):
            value = value[len(wake):].strip()
            break
    if not value:
        return "AMBIGUOUS"
    if value in YES_PHRASES:
        return "YES"
    if value in NO_PHRASES:
        return "NO"
    return "AMBIGUOUS"


def format_duration_pt(seconds: int) -> str:
    """Formata duração em PT-BR: ``5 minuto(s)``, ``1 minuto e 30 segundos``."""
    total = max(0, int(seconds or 0))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    parts: list[str] = []
    if hours:
        parts.append(f"{hours} hora" + ("s" if hours > 1 else ""))
    if minutes:
        parts.append(f"{minutes} minuto" + ("s" if minutes > 1 else ""))
    if secs:
        parts.append(f"{secs} segundo" + ("s" if secs > 1 else ""))
    if not parts:
        return "0 segundos"
    if len(parts) > 1:
        return ", ".join(parts[:-1]) + " e " + parts[-1]
    return parts[0]


@dataclass(frozen=True)
class PowerRequest:
    """Pedido de energia aguardando confirmação/execução."""

    action: str  # "shutdown" | "restart"
    delay_seconds: int
    token: int


class PowerController(QObject):
    """Máquina de estados da confirmação por voz e do agendamento de energia."""

    # Fala curta pedida pelo controlador (feedback/cancelamento/agendamento).
    speak_requested = Signal(str)

    # Comandos internos despachados para a thread Qt do QObject.
    _ui_command = Signal(str, object)

    def __init__(
        self,
        power_service,
        config_manager=None,
        audio=None,
        parent=None,
        clock=None,
    ) -> None:
        super().__init__(parent)
        self._service = power_service
        self._config = config_manager
        self._audio = audio
        self._clock = clock or time.monotonic
        self._lock = threading.RLock()

        # Identidade (Python puro) da thread que criou este QObject: QTimer,
        # ``speak`` e ``trigger_listening`` só podem rodar nela. NUNCA usar
        # QThread::currentThread para descobrir isso: chamado de uma
        # ``threading.Thread`` (worker de STT ou ``BackseatPowerExec``) o Qt
        # adota a thread e o wrapper do Shiboken pode ser finalizado no fim
        # dela -> SIGSEGV nativo (exit 139 no CI Linux). Assume que o
        # PowerController permanece na thread Qt em que foi criado (nenhum
        # ``moveToThread`` é feito no projeto).
        self._ui_thread_ident = threading.get_ident()
        # Threads daemon de execução vivas (para o join determinístico do
        # shutdown). Sempre acessadas sob ``self._lock``.
        self._exec_threads: set[threading.Thread] = set()

        self._state = STATE_IDLE
        self._pending: PowerRequest | None = None
        self._scheduled_action: str | None = None
        self._deadline_monotonic = 0.0
        self._prompt_armed = False
        self._prompt_tts_generation: int | None = None
        self._token = 0
        self._closing = False
        # ``True`` a partir de shutdown(): nenhum comando de UI/QTimer novo é
        # aceito e nenhuma thread de execução é criada.
        self._closed = False
        # Evento armado antes da fala de confirmação: a thread de execução espera
        # a fala terminar (teto CONFIRM_SPEECH_WAIT_SECONDS) antes de fechar apps.
        self._speech_wait_event: threading.Event | None = None

        # Todos os QTimers pertencem à thread Qt principal (onde o controller é
        # criado). Nunca são iniciados/parados fora dela (ver _post_ui).
        self._confirm_watchdog = QTimer(self)
        self._confirm_watchdog.setSingleShot(True)
        self._confirm_watchdog.timeout.connect(self._on_confirm_timeout)
        self._cooldown_timer = QTimer(self)
        self._cooldown_timer.setSingleShot(True)
        self._cooldown_timer.timeout.connect(self._start_confirm_listening)
        self._schedule_timer = QTimer(self)
        self._schedule_timer.setSingleShot(True)
        self._schedule_timer.timeout.connect(self._on_schedule_fired)
        self._warn_timer = QTimer(self)
        self._warn_timer.setSingleShot(True)
        self._warn_timer.timeout.connect(self._on_warn_fired)

        self._ui_command.connect(self._run_ui_command, Qt.QueuedConnection)

    # ------------------------------------------------------------------ #
    # Configuração / estado (thread-safe)
    # ------------------------------------------------------------------ #
    def set_audio(self, audio) -> None:
        self._audio = audio

    def _config_get(self, key: str, default):
        if self._config is None:
            return default
        try:
            value = self._config.get(key, default)
        except Exception:
            return default
        return default if value is None else value

    def _is_stealth(self) -> bool:
        return bool(self._config_get("stealth_mode", False))

    def _confirm_timeout_seconds(self) -> float:
        try:
            value = float(self._config_get(
                "power_confirm_timeout_seconds", CONFIRM_TIMEOUT_DEFAULT_SECONDS
            ))
        except (TypeError, ValueError):
            value = CONFIRM_TIMEOUT_DEFAULT_SECONDS
        return max(1.0, value)

    def _grace_seconds(self) -> float:
        try:
            value = float(self._config_get("power_app_grace_seconds", 4))
        except (TypeError, ValueError):
            value = 4.0
        return max(0.0, value)

    def _wake_words(self) -> list[str]:
        words = list(_DEFAULT_WAKE_WORDS)
        configured = str(self._config_get("wake_word", "") or "").strip()
        if configured:
            words.insert(0, configured)
        aliases = self._config_get("wake_word_aliases", []) or []
        if isinstance(aliases, (list, tuple)):
            words.extend(str(item) for item in aliases if item)
        return words

    @property
    def state(self) -> str:
        with self._lock:
            return self._state

    def awaiting_answer(self) -> bool:
        with self._lock:
            return self._state == STATE_AWAITING_ANSWER and self._pending is not None

    def awaiting_confirmation(self) -> bool:
        with self._lock:
            return (
                self._state in (STATE_WAITING_SPEECH, STATE_AWAITING_ANSWER)
                and self._pending is not None
            )

    def has_unarmed_prompt(self) -> bool:
        with self._lock:
            return self._state == STATE_WAITING_SPEECH and not self._prompt_armed

    def scheduled_action(self) -> str | None:
        with self._lock:
            return self._scheduled_action if self._state == STATE_SCHEDULED else None


    # ------------------------------------------------------------------ #
    # Pedido de energia
    # ------------------------------------------------------------------ #
    def request(self, action: str, delay_seconds: int = 0) -> str:
        """Registra um pedido e devolve a pergunta curta de confirmação."""
        act = str(action or "").strip().lower()
        if act not in ("shutdown", "restart"):
            return "Ação de energia não suportada."
        try:
            delay = int(delay_seconds or 0)
        except (TypeError, ValueError):
            delay = 0
        delay = max(0, min(MAX_DELAY_SECONDS, delay))
        with self._lock:
            if self._state == STATE_SCHEDULED and self._scheduled_action:
                remaining = max(
                    0, int(round(self._deadline_monotonic - self._clock()))
                )
                label = (
                    "desligamento"
                    if self._scheduled_action == "shutdown"
                    else "reinício"
                )
                return (
                    f"Já existe um {label} agendado em {format_duration_pt(remaining)}. "
                    "Diga cancelar desligamento se quiser cancelar."
                )
            self._token += 1
            self._pending = PowerRequest(
                action=act, delay_seconds=delay, token=self._token
            )
            self._state = STATE_WAITING_SPEECH
            self._prompt_armed = False
            self._prompt_tts_generation = None
        # Substitui eventual confirmação pendente: limpa cooldown/watchdog.
        self._post_ui("stop_confirm_timers", None)
        return self._question_text(act, delay)

    @staticmethod
    def _question_text(action: str, delay: int) -> str:
        verb = "desligar" if action == "shutdown" else "reiniciar"
        if delay <= 0:
            return f"Tem certeza de que deseja {verb} o computador?"
        return (
            f"Tem certeza de que deseja {verb} o computador em "
            f"{format_duration_pt(delay)}?"
        )

    # ------------------------------------------------------------------ #
    # Despacho thread-safe para a thread Qt (QTimer/áudio só lá)
    # ------------------------------------------------------------------ #
    def _post_ui(self, kind: str, payload=None) -> None:
        """Executa comando de UI/timer na thread do QObject (nunca fora dela).

        ``threading.get_ident()`` (Python puro) decide se o comando roda direto
        ou é enfileirado; nenhuma API do Qt é chamada por thread worker além do
        ``emit`` (``Qt.QueuedConnection``), o que evita o crash do
        QThread::currentThread em threads ``threading.Thread``. Após
        ``shutdown()`` — ou com o QObject C++ já destruído — o comando é
        descartado em silêncio.
        """
        if self._closed or not _is_qt_object_valid(self):
            return
        if threading.get_ident() == self._ui_thread_ident:
            self._run_ui_command(kind, payload)
            return
        if QCoreApplication.instance() is None:
            return  # app Qt já encerrado: não posta evento em Qt morto
        self._ui_command.emit(kind, payload)

    @Slot(str, object)
    def _run_ui_command(self, kind: str, payload) -> None:
        if self._closed and kind not in ("stop_all_timers", "stop_confirm_timers"):
            # shutdown() já encerrou o controlador: comandos atrasados (de
            # timers ou eventos enfileirados) são ignorados. Parar timers
            # continua permitido e é idempotente.
            return
        if kind == "stop_confirm_timers":
            self._cooldown_timer.stop()
            self._confirm_watchdog.stop()
        elif kind == "stop_all_timers":
            self._cooldown_timer.stop()
            self._confirm_watchdog.stop()
            self._schedule_timer.stop()
            self._warn_timer.stop()
        elif kind == "start_cooldown":
            with self._lock:
                if self._state != STATE_WAITING_SPEECH or self._pending is None:
                    return
            self._cooldown_timer.start(CONFIRM_COOLDOWN_MS)
        elif kind == "schedule":
            delay = int(payload or 0)
            self._schedule_timer.start(max(1, delay) * 1000)
            if delay > WARN_MIN_DELAY_SECONDS:
                self._warn_timer.start(max(1, delay - WARN_BEFORE_SECONDS) * 1000)
        elif kind == "speak":
            text = str(payload or "")
            if text:
                self.speak_requested.emit(text)
        elif kind == "listen":
            self._start_confirm_listening()


    # ------------------------------------------------------------------ #
    # Fala da pergunta → escuta de confirmação
    # ------------------------------------------------------------------ #
    def arm_prompt_generation(self, generation: int | None) -> None:
        """Chamado na thread Qt logo após ``audio.speak(pergunta)`` retornar."""
        muted = bool(getattr(self._audio, "is_muted", False))
        try:
            gen = int(generation or 0)
        except (TypeError, ValueError):
            gen = 0
        cancelled = False
        with self._lock:
            if self._state != STATE_WAITING_SPEECH or self._pending is None:
                return
            if gen <= 0 or muted:
                self._cancel_locked()
                cancelled = True
            else:
                self._prompt_armed = True
                self._prompt_tts_generation = gen
        if cancelled:
            print(
                "[Power] Confirmação impossível (sem fala ou microfone mudo); "
                "comando cancelado.",
                flush=True,
            )
            if muted and not self._is_stealth():
                self._emit_speak(
                    "O microfone está mutado, então não consigo confirmar por voz. "
                    "Comando cancelado."
                )

    def on_prompt_completed(self, generation: int) -> None:
        """Conectado a ``AudioEngine.speaking_completed(int)`` (thread Qt)."""
        try:
            gen = int(generation or 0)
        except (TypeError, ValueError):
            gen = 0
        with self._lock:
            if self._speech_wait_event is not None and self._state == STATE_EXECUTING:
                # Fala "Confirmado..."/"Desligando agora." terminou.
                self._speech_wait_event.set()
        with self._lock:
            if self._state != STATE_WAITING_SPEECH or not self._prompt_armed:
                return
            if self._pending is None:
                return
            if (
                self._prompt_tts_generation is not None
                and gen != self._prompt_tts_generation
            ):
                return  # TTS antigo/obsoleto: ignora
            self._prompt_armed = False  # evita reentrada
        self._post_ui("start_cooldown", None)

    # ------------------------------------------------------------------ #
    # Fala de confirmação → execução (Evento com teto de espera)
    # ------------------------------------------------------------------ #
    def _arm_speech_wait(self) -> None:
        """Arma o Event que a execução aguarda (fim da fala de confirmação)."""
        with self._lock:
            if self._is_stealth() or self._audio is None:
                self._speech_wait_event = None
                return
            self._speech_wait_event = threading.Event()

    def _release_speech_wait(self) -> None:
        """Sinaliza e descarta o Event de espera (idempotente)."""
        with self._lock:
            event = self._speech_wait_event
            self._speech_wait_event = None
        if event is not None:
            event.set()

    def _wait_for_confirmation_speech(self) -> None:
        """Espera a fala terminar; teto duro de ``CONFIRM_SPEECH_WAIT_SECONDS``."""
        with self._lock:
            event = self._speech_wait_event
        if event is None:
            return
        # Nunca corta a fala e nunca trava se o TTS falhar/for cancelado.
        event.wait(CONFIRM_SPEECH_WAIT_SECONDS)

    def on_speech_finished(self) -> None:
        """Slot (thread Qt) para ``AudioEngine.speaking_finished``."""
        with self._lock:
            event = self._speech_wait_event
            if event is None or self._state != STATE_EXECUTING:
                return
        event.set()

    def _start_confirm_listening(self) -> None:
        """Fim do cooldown anti-eco (thread Qt): abre escuta única de confirmação."""
        timeout_s = self._confirm_timeout_seconds()
        with self._lock:
            if self._state != STATE_WAITING_SPEECH or self._pending is None:
                return
            self._state = STATE_AWAITING_ANSWER
        self._confirm_watchdog.start(int(round(timeout_s * 1000)))
        audio = self._audio
        if audio is None:
            return
        try:
            audio.trigger_listening(
                is_follow_up=False,
                origin="confirm",
                wait_seconds=float(timeout_s),
                chime=False,
            )
        except Exception as exc:
            print(f"[Power] Falha ao abrir escuta de confirmação: {exc}", flush=True)

    def _emit_speak(self, text: str) -> None:
        self._post_ui("speak", text)


    # ------------------------------------------------------------------ #
    # Resposta da confirmação (chamada da thread worker de STT)
    # ------------------------------------------------------------------ #
    def handle_transcript(self, text: str | None) -> bool:
        """Consome a transcrição durante AWAITING_ANSWER. ``True`` = consumida."""
        with self._lock:
            if self._state != STATE_AWAITING_ANSWER or self._pending is None:
                return False
        if text is None:
            self._fail_transcript(
                "Não consegui entender sua confirmação. Comando cancelado por segurança.",
                "sem transcrição",
            )
            return True
        raw = str(text).strip()
        if not raw:
            # Ruído vazio: só mantém a janela se o engine ainda estiver escutando;
            # se já saiu de escuta, cancela por segurança.
            audio = self._audio
            engine_state = str(getattr(audio, "state", "")) if audio is not None else ""
            if engine_state == "listening":
                return True
            self._fail_transcript(
                "Não entendi uma confirmação clara. Comando cancelado por segurança.",
                "transcrição vazia",
            )
            return True
        verdict = parse_confirmation(raw, self._wake_words())
        pending: PowerRequest | None = None
        with self._lock:
            if self._state != STATE_AWAITING_ANSWER or self._pending is None:
                return True
            pending = self._pending
            if verdict == "YES":
                if pending.delay_seconds > 0:
                    self._state = STATE_SCHEDULED
                    self._scheduled_action = pending.action
                    self._deadline_monotonic = self._clock() + pending.delay_seconds
                else:
                    self._state = STATE_EXECUTING
                self._pending = None
                self._prompt_armed = False
                self._prompt_tts_generation = None
            else:
                self._cancel_locked()
        self._post_ui("stop_confirm_timers", None)
        if verdict == "YES":
            self._on_confirmed(pending)
        elif verdict == "NO":
            self._emit_speak(self._cancel_phrase(pending.action))
        else:
            print(
                "[Power] Confirmação ambígua; comando cancelado por segurança.",
                flush=True,
            )
            self._emit_speak(
                "Não entendi uma confirmação clara. Comando cancelado por segurança."
            )
        return True

    @staticmethod
    def _cancel_phrase(action: str) -> str:
        return (
            "Certo, desligamento cancelado."
            if action == "shutdown"
            else "Certo, reinício cancelado."
        )

    def _fail_transcript(self, message: str, reason: str) -> None:
        with self._lock:
            if self._state != STATE_AWAITING_ANSWER:
                return
            self._cancel_locked()
        self._post_ui("stop_confirm_timers", None)
        print(f"[Power] Confirmação cancelada ({reason}).", flush=True)
        self._emit_speak(message)

    def _cancel_locked(self) -> None:
        self._state = STATE_IDLE
        self._pending = None
        self._prompt_armed = False
        self._prompt_tts_generation = None

    def _on_confirm_timeout(self) -> None:
        """Watchdog de 10 s (thread Qt): sem resposta clara ⇒ cancela."""
        self.cancel_pending("timeout", speak_feedback=True)

    def cancel_pending(
        self, reason: str = "cancelled", speak_feedback: bool = True
    ) -> bool:
        """Cancela WAITING_SPEECH/AWAITING_ANSWER (interrupt, hotkey, timeout...)."""
        with self._lock:
            if (
                self._state not in (STATE_WAITING_SPEECH, STATE_AWAITING_ANSWER)
                or self._pending is None
            ):
                return False
            action = self._pending.action
            self._cancel_locked()
        self._post_ui("stop_confirm_timers", None)
        print(f"[Power] Confirmação pendente cancelada ({reason}).", flush=True)
        if speak_feedback:
            if reason == "timeout":
                self._emit_speak(
                    "Não recebi uma resposta a tempo. Comando cancelado por segurança."
                )
            else:
                self._emit_speak(self._cancel_phrase(action))
        return True


    # ------------------------------------------------------------------ #
    # Confirmação aceita: executa agora ou agenda timer interno
    # ------------------------------------------------------------------ #
    def _on_confirmed(self, pending: PowerRequest) -> None:
        action = pending.action
        if pending.delay_seconds <= 0:
            self._arm_speech_wait()
            self._emit_speak(
                "Confirmado. Fechando aplicativos e desligando o computador."
                if action == "shutdown"
                else "Confirmado. Fechando aplicativos e reiniciando o computador."
            )
            self._spawn_exec(pending)
            return
        self._post_ui("schedule", int(pending.delay_seconds))
        label = "Desligamento" if action == "shutdown" else "Reinício"
        cancel_hint = (
            "Diga cancelar desligamento para cancelar."
            if action == "shutdown"
            else "Diga cancelar reinício para cancelar."
        )
        self._emit_speak(
            f"{label} agendado para daqui a "
            f"{format_duration_pt(pending.delay_seconds)}. {cancel_hint}"
        )

    def _spawn_exec(self, pending: PowerRequest) -> bool:
        """Cria e registra a thread daemon ``BackseatPowerExec``.

        Sob ``self._lock`` para não correr com ``shutdown()``: depois de
        fechado o controlador não cria mais thread nenhuma (nada é executado
        após o shutdown do app) e a thread criada já entra em
        ``self._exec_threads``, garantindo o ``join`` determinístico.
        """
        with self._lock:
            if self._closed:
                return False
            thread = threading.Thread(
                target=self._execute_now,
                args=(pending,),
                daemon=True,
                name="BackseatPowerExec",
            )
            self._exec_threads.add(thread)
            thread.start()
        return True

    def _execute_now(self, pending: PowerRequest) -> None:
        """Executa fechamento gracioso + comando do SO (thread daemon)."""
        try:
            action = pending.action
            service = self._service
            grace = self._grace_seconds()
            ok = False
            msg = ""
            # Espera a fala "Confirmado..."/"Desligando agora." terminar (teto de
            # 3.5s) para não cortar a confirmação nem desligar no meio do áudio.
            self._wait_for_confirmation_speech()
            self._release_speech_wait()
            try:
                report = service.close_user_apps(grace)
                remaining = list(getattr(report, "remaining", []) or [])
                closed = int(getattr(report, "closed", 0) or 0)
                if remaining:
                    shown = ", ".join(str(name) for name in remaining[:8])
                    print(
                        f"[Power] Após {grace:.1f}s ainda abertos "
                        f"({len(remaining)}): {shown}",
                        flush=True,
                    )
                else:
                    print(f"[Power] Apps fechados graciosamente: {closed}", flush=True)
                ok, msg = service.execute(action)
            except Exception as exc:
                ok, msg = False, f"erro inesperado: {exc}"
            with self._lock:
                if self._state == STATE_EXECUTING:
                    self._state = STATE_IDLE
            if ok:
                print(f"[Power] Ação '{action}' despachada: {msg}", flush=True)
            else:
                print(f"[Power] Falha ao executar '{action}': {msg}", flush=True)
                verb = "desligar" if action == "shutdown" else "reiniciar"
                self._emit_speak(f"Não consegui {verb} o computador. {msg}")
        finally:
            # Sai do registro antes de a thread terminar (o shutdown faz join).
            with self._lock:
                self._exec_threads.discard(threading.current_thread())

    def _on_warn_fired(self) -> None:
        with self._lock:
            if self._state != STATE_SCHEDULED or not self._scheduled_action:
                return
            action = self._scheduled_action
        if action == "shutdown":
            self._emit_speak(
                "Desligando em 30 segundos. Diga cancelar desligamento para cancelar."
            )
        else:
            self._emit_speak(
                "Reiniciando em 30 segundos. Diga cancelar reinício para cancelar."
            )

    def _on_schedule_fired(self) -> None:
        """Timer interno venceu (thread Qt): executa em thread daemon."""
        with self._lock:
            if self._state != STATE_SCHEDULED or not self._scheduled_action:
                return
            action = self._scheduled_action
            self._scheduled_action = None
            self._deadline_monotonic = 0.0
            self._state = STATE_EXECUTING
            pending = PowerRequest(action=action, delay_seconds=0, token=self._token)
        self._arm_speech_wait()
        if action == "shutdown":
            self._emit_speak("Desligando o computador agora.")
        else:
            self._emit_speak("Reiniciando o computador agora.")
        self._spawn_exec(pending)


    # ------------------------------------------------------------------ #
    # Cancelamento agendado / interrupção / encerramento
    # ------------------------------------------------------------------ #
    def cancel_scheduled(self) -> str:
        with self._lock:
            if self._state != STATE_SCHEDULED or not self._scheduled_action:
                return "Não há nenhum desligamento ou reinício agendado."
            action = self._scheduled_action
            self._scheduled_action = None
            self._deadline_monotonic = 0.0
            self._state = STATE_IDLE
        self._post_ui("stop_all_timers", None)
        try:
            service = self._service
            if service is not None:
                service.cancel_os_schedule()
        except Exception as exc:
            print(f"[Power] Cancelamento legado do SO (best-effort): {exc}", flush=True)
        print(f"[Power] Agendamento de '{action}' cancelado por voz.", flush=True)
        return (
            "Desligamento agendado cancelado."
            if action == "shutdown"
            else "Reinício agendado cancelado."
        )

    def on_interrupt(self) -> None:
        """Barge-in/stop-word durante pergunta ou resposta (silencioso).

        Intencionalmente NÃO emite fala: o usuário acabou de interromper e uma
        fala de feedback atropelaria o novo comando que ele está iniciando.
        """
        with self._lock:
            if self._state not in (STATE_WAITING_SPEECH, STATE_AWAITING_ANSWER):
                return
            if self._pending is None:
                return
            self._cancel_locked()
        self._post_ui("stop_confirm_timers", None)
        print(
            "[Power] Confirmação pendente cancelada por interrupção (barge-in).",
            flush=True,
        )

    def shutdown(self) -> None:
        """Encerramento do app: para timers, cancela agendamentos e drena threads.

        Determinístico e livre de corrida: marca ``_closed`` sob lock (nenhuma
        thread nova nasce a partir daqui), acorda quem espera a fala de
        confirmação, para todos os timers e faz ``join`` das threads
        ``BackseatPowerExec`` **fora** do lock (a thread de execução também
        pega ``_lock`` no seu ``finally``).
        """
        with self._lock:
            had_schedule = (
                self._state == STATE_SCHEDULED and self._scheduled_action is not None
            )
            self._cancel_locked()
            self._scheduled_action = None
            self._deadline_monotonic = 0.0
            self._closing = True
            self._closed = True
            threads = list(self._exec_threads)
        # Acorda uma eventual espera pela fala "Confirmado..."/"Desligando
        # agora." antes do join, para a execução sair rápido.
        self._release_speech_wait()
        # Para os timers sem depender de _post_ui (que descarta tudo pós-_closed).
        if threading.get_ident() == self._ui_thread_ident:
            self._run_ui_command("stop_all_timers", None)
        elif _is_qt_object_valid(self) and QCoreApplication.instance() is not None:
            self._ui_command.emit("stop_all_timers", None)
        current = threading.current_thread()
        for thread in threads:
            if thread is not current:
                thread.join(timeout=1.5)
        if had_schedule:
            print("[Power] agendamento cancelado no fechamento do app", flush=True)
        else:
            print(
                "[Power] Controlador de energia encerrado sem agendamentos.",
                flush=True,
            )


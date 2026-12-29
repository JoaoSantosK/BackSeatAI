from __future__ import annotations

import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from google.genai import types

from core.os_adapter import SystemAudioError
from skills.text_normalizer import canonicalize_app_name


class ToolsRegistry:
    """Registro de todas as funções executáveis pelo Gemini via Function Calling."""

    def __init__(self, config_manager, os_adapter, timer_manager, spotify_skill, brain=None, power_controller=None):
        self.config = config_manager
        self.os = os_adapter
        self.timers = timer_manager
        self.spotify = spotify_skill
        self.brain = brain
        # Controlador de energia (confirmação obrigatória por voz + timer
        # interno). Opcional para retrocompatibilidade de testes/fakes: quando
        # ausente, vale o caminho legado via ``os.power_action``.
        self.power = power_controller
        self._stealth_callback: Optional[Callable[[bool], None]] = None
        self._functions: Dict[str, Callable[..., str]] = {}
        self._register_functions()

    def set_stealth_callback(self, cb: Callable[[bool], None]) -> None:
        self._stealth_callback = cb

    # ------------------------------------------------------------------ #
    # Registro das funções Python (implementacao + execucao por nome)
    # ------------------------------------------------------------------ #
    def _register_functions(self) -> None:
        self._functions["control_media"] = self.control_media
        self._functions["play_spotify"] = self.play_spotify
        self._functions["get_current_datetime"] = self.get_current_datetime
        self._functions["create_timer"] = self.create_timer
        self._functions["get_timers_status"] = self.get_timers_status
        self._functions["cancel_timer"] = self.cancel_timer
        self._functions["control_stopwatch"] = self.control_stopwatch
        self._functions["control_pomodoro"] = self.control_pomodoro
        self._functions["open_application"] = self.open_application
        self._functions["open_game"] = self.open_game
        self._functions["open_workspace"] = self.open_workspace
        self._functions["read_clipboard"] = self.read_clipboard
        self._functions["save_quick_note"] = self.save_quick_note
        self._functions["system_power_action"] = self.system_power_action
        self._functions["control_system_audio"] = self.control_system_audio
        self._functions["toggle_microphone_mute"] = self.toggle_microphone_mute
        self._functions["take_screenshot"] = self.take_screenshot
        self._functions["get_system_resources"] = self.get_system_resources
        self._functions["web_search"] = self.web_search
        self._functions["set_stealth_mode"] = self.set_stealth_mode
        self._functions["run_routine"] = self.run_routine

    # ------------------------------------------------------------------ #
    # Executor generico (chamado pelo GeminiBrain apos o Function Calling)
    # ------------------------------------------------------------------ #
    def execute(self, name: str, **kwargs) -> str:
        fn = self._functions.get(name)
        if fn is None:
            return f"Ferramenta desconhecida: {name}"
        try:
            result = fn(**kwargs)
            print(f"[Tool] {name}({kwargs}) -> {result}", flush=True)
            return result
        except TypeError as exc:
            err = f"Parametros invalidos para {name}: {exc}"
            print(f"[Tool] {name}({kwargs}) -> ERRO: {err}", flush=True)
            return err
        except Exception as exc:
            err = f"Erro ao executar {name}: {exc}"
            print(f"[Tool] {name}({kwargs}) -> ERRO: {err}", flush=True)
            return err

    # ------------------------------------------------------------------ #
    # 1. Midia
    # ------------------------------------------------------------------ #
    def control_media(self, action: str) -> str:
        """Controla reprodução de mídia global (play/pause, próximo, anterior, mudo, volume)."""
        self.os.media_action(action)
        return f"Mídia executada: {action}."

    # ------------------------------------------------------------------ #
    # 2. Spotify
    # ------------------------------------------------------------------ #
    def play_spotify(self, query: str, search_type: str = "") -> str:
        """Busca e toca música/artista/playlist/álbum no Spotify.

        ``search_type`` vazio ("") = detecção automática: prioriza playlist
        quando a query cita "playlist" (ex.: "supremacy playlist").
        """
        return self.spotify.play(query, search_type)

    # ------------------------------------------------------------------ #
    # 3. Data/hora atual
    # ------------------------------------------------------------------ #
    def get_current_datetime(self) -> str:
        """Retorna a data e hora atual formatada em PT-BR."""
        now = datetime.datetime.now()
        dias = [
            "segunda-feira", "terça-feira", "quarta-feira", "quinta-feira",
            "sexta-feira", "sábado", "domingo",
        ]
        dia_semana = dias[now.weekday()]
        return f"Hoje é {dia_semana}, {now.day:02d}/{now.month:02d}/{now.year}, e agora são {now.hour:02d}:{now.minute:02d}."

    # ------------------------------------------------------------------ #
    # 4. Criar timer
    # ------------------------------------------------------------------ #
    def create_timer(self, name: str, minutes: float = 0.0, seconds: int = 0) -> str:
        """Cria um timer nomeado com minutos e segundos."""
        nome = (name or "timer").strip()
        try:
            min_val = float(minutes)
        except (TypeError, ValueError):
            min_val = 0.0
        try:
            sec_val = int(seconds)
        except (TypeError, ValueError):
            sec_val = 0
        self.timers.create_timer(nome, min_val, sec_val)
        return f"Timer '{nome}' criado para {int(min_val)}min {sec_val}s."

    # ------------------------------------------------------------------ #
    # 5. Status dos timers
    # ------------------------------------------------------------------ #
    def get_timers_status(self) -> str:
        """Lista todos os timers ativos e seus tempos restantes."""
        timers = self.timers.list_timers()
        if not timers:
            return "Nenhum timer ativo."
        return "Timers ativos: " + "; ".join(timers)

    # ------------------------------------------------------------------ #
    # 6. Cancelar timer
    # ------------------------------------------------------------------ #
    def cancel_timer(self, name: str = "todos") -> str:
        """Cancela um timer específico ou todos (name='todos')."""
        self.timers.cancel_timer(name)
        if name == "todos":
            return "Todos os timers foram cancelados."
        return f"Timer '{name}' cancelado."

    # ------------------------------------------------------------------ #
    # 7. Cronômetro
    # ------------------------------------------------------------------ #
    def control_stopwatch(self, action: str) -> str:
        """Controla o cronômetro: start, pause, reset, status."""
        return self.timers.stopwatch_action(action)

    # ------------------------------------------------------------------ #
    # 8. Pomodoro
    # ------------------------------------------------------------------ #
    def control_pomodoro(self, action: str, focus_minutes: int = 50, break_minutes: int = 10, cycles: int = 4) -> str:
        """Controla o Pomodoro: start, stop, status."""
        if action == "start":
            return self.timers.start_pomodoro(focus_minutes, break_minutes, cycles)
        if action == "stop":
            return self.timers.stop_pomodoro()
        if action == "status":
            return self.timers.pomodoro_status()
        return "Ação de Pomodoro inválida."

    # ------------------------------------------------------------------ #
    # 9. Abrir aplicativo
    # ------------------------------------------------------------------ #
    def open_application(self, app_name: str) -> str:
        """Abre um aplicativo pelo nome (vscode, intellij, pycharm, dbeaver, pgadmin, firefox, chrome, spotify...)."""
        canonical = canonicalize_app_name(app_name)
        if self.os.launch_app(canonical):
            return f"Aplicativo '{canonical}' iniciado."
        # Fallback: pode ser um jogo/launcher reconhecido pela descoberta automática.
        launcher = getattr(self.os, "launch_game", None)
        if callable(launcher):
            ok, message = launcher(app_name, None)
            if ok:
                return message
        return f"Não foi possível iniciar '{canonical or app_name}'."

    def open_game(self, game_name: str, store: str = "") -> str:
        """Abre um jogo/launcher instalado pelo nome, opcionalmente filtrando a loja.

        Lojas suportadas: steam, epic, heroic, lutris, riot, ea, battlenet,
        ubisoft, gog, xbox, prism e minecraft.
        """
        launcher = getattr(self.os, "launch_game", None)
        if not callable(launcher):
            return f"Não foi possível abrir '{game_name}'."
        _ok, message = launcher(game_name, store or None)
        return message

    # ------------------------------------------------------------------ #
    # 10. Abrir workspace
    # ------------------------------------------------------------------ #
    def open_workspace(self, workspace_name: str, ide: str = "vscode") -> str:
        """Abre um workspace cadastrado na IDE especificada."""
        if self.os.open_workspace(workspace_name, ide):
            return f"Workspace '{workspace_name}' aberto no {ide}."
        return f"Não foi possível abrir o workspace '{workspace_name}'."

    # ------------------------------------------------------------------ #
    # 11. Ler área de transferência
    # ------------------------------------------------------------------ #
    def read_clipboard(self) -> str:
        """Lê o texto da área de transferência (máximo 4000 caracteres)."""
        return self.os.read_clipboard()

    # ------------------------------------------------------------------ #
    # 12. Salvar nota rápida
    # ------------------------------------------------------------------ #
    def save_quick_note(self, content: str, title: str = "") -> str:
        """Salva uma nota rápida em Markdown com timestamp no arquivo de notas configurado."""
        notes_path = Path(self._resolve_notes_path())
        notes_path.parent.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
        header = f"## {title}\n" if title else ""
        entry = f"\n[{timestamp}]\n{header}{content}\n"
        with open(notes_path, "a", encoding="utf-8") as f:
            f.write(entry)
        return f"Nota salva em {notes_path}."

    def _resolve_notes_path(self) -> str:
        """Resolve o caminho de notas sem persistir absolutos no ``DEFAULT_CONFIG``.

        Prioriza ``ConfigManager.resolve_notes_path()`` (que cai no padrão da
        máquina quando vazio) e mantém compatibilidade com configs fake dos testes.
        """
        resolver = getattr(self.config, "resolve_notes_path", None)
        if callable(resolver):
            return str(resolver())
        raw = str(self.config.get("notes_path", "") or "").strip()
        if raw:
            return raw
        from core.config_manager import default_notes_path
        return default_notes_path()

    # ------------------------------------------------------------------ #
    # 13. Ação de energia/sistema
    # ------------------------------------------------------------------ #
    @staticmethod
    def _os_power_action_result(os_adapter, action: str, delay_minutes: int = 0) -> tuple[bool, str]:
        """Normaliza o retorno de ``os.power_action`` (``(ok, msg)`` ou legado None)."""
        try:
            result = os_adapter.power_action(action, delay_minutes)
        except Exception as exc:
            return False, str(exc)
        if isinstance(result, tuple) and len(result) == 2:
            return bool(result[0]), str(result[1] or "")
        return True, ""

    def request_power_action(self, action: str, delay_seconds: int = 0) -> str:
        """Pede desligar/reiniciar; devolve a pergunta de confirmação por voz.

        Usado pelas rotas rápidas do ``FastCommandRouter``. Quando não há
        ``PowerController`` (fakes/legado), nunca executa energia direto: pede
        confirmação explícita pelo fluxo antigo apenas para lock/suspend.
        """
        act = str(action or "").strip().lower()
        if act not in ("shutdown", "restart"):
            return "Ação de energia não suportada."
        try:
            delay = max(0, min(86400, int(delay_seconds or 0)))
        except (TypeError, ValueError):
            delay = 0
        if self.power is not None:
            return str(self.power.request(act, delay))
        return "Não consigo confirmar uma ação de energia por voz agora. Comando não executado."

    def cancel_scheduled_power(self) -> str:
        """Cancela desligamento/reinício agendado (timer interno + legado do SO)."""
        if self.power is not None:
            return str(self.power.cancel_scheduled())
        ok, _msg = self._os_power_action_result(self.os, "cancel_shutdown", 0)
        if not ok:
            return "Não há nenhum desligamento ou reinício agendado."
        return "Cancelando desligamento/reinício agendado."

    def system_power_action(self, action: str, delay_minutes: int = 0) -> str:
        """Executa ação de energia: lock, suspend, shutdown, restart, cancel_shutdown.

        ``shutdown``/``restart`` passam OBRIGATORIAMENTE pelo ``PowerController``
        (confirmação por voz + timer interno) quando ele existe — inclusive
        quando o pedido chega via Function Calling do Gemini.
        """
        act = str(action or "").strip().lower()
        try:
            delay_min = max(0, int(float(delay_minutes or 0)))
        except (TypeError, ValueError):
            delay_min = 0
        if act in ("shutdown", "restart") and self.power is not None:
            return str(self.power.request(act, delay_min * 60))
        if act == "cancel_shutdown" and self.power is not None:
            return str(self.power.cancel_scheduled())
        if act in ("shutdown", "restart", "cancel_shutdown"):
            ok, msg = self._os_power_action_result(self.os, act, delay_min)
            if not ok:
                if act == "cancel_shutdown":
                    return f"Não foi possível cancelar o agendamento: {msg}"
                verbo = "desligar" if act == "shutdown" else "reiniciar"
                return f"Não consegui {verbo} o computador: {msg}"
            if act == "cancel_shutdown":
                return "Cancelando desligamento/reinício agendado."
            rotulo = "Desligando" if act == "shutdown" else "Reiniciando"
            if delay_min > 0:
                return f"{rotulo} em {delay_min} minuto(s)."
            return f"{rotulo} o computador agora."
        # lock / suspend: ação direta (não encerra o SO; mantém comportamento).
        ok, msg = self._os_power_action_result(self.os, act, delay_min)
        if not ok and act in ("lock", "suspend"):
            return f"Não foi possível executar '{act}': {msg}"
        if act == "lock":
            return "Travando a sessão."
        if act == "suspend":
            return "Suspendendo o sistema."
        return f"Ação de energia executada: {act}."

    # ------------------------------------------------------------------ #
    # 14. Controle de áudio do sistema
    # ------------------------------------------------------------------ #
    def control_system_audio(self, action: str, level: int = -1) -> str:
        """Controla volume/mudo do sistema: mute, unmute, set, up, down.

        Repassa erros reais do backend (ex.: Windows sem ``pycaw``/``comtypes``)
        em vez de reportar sucesso sem alterar o volume.
        """
        try:
            self.os.set_system_volume(action, level)
        except SystemAudioError as exc:
            return str(exc)
        if action == "mute":
            return "Áudio do sistema mutado."
        if action == "unmute":
            return "Áudio do sistema ativado."
        if action == "set":
            return f"Volume definido para {level}%."
        if action == "up":
            return "Volume aumentado."
        if action == "down":
            return "Volume diminuído."
        return f"Ação de áudio executada: {action}."

    # ------------------------------------------------------------------ #
    # 15. Mutar/desmutar microfone
    # ------------------------------------------------------------------ #
    def toggle_microphone_mute(self, mode: str = "toggle") -> str:
        """Controla o mute do microfone: mute, unmute, toggle."""
        self.os.toggle_mic_mute(mode)
        if mode == "mute":
            return "Microfone mutado."
        if mode == "unmute":
            return "Microfone ativado."
        return "Estado do microfone alternado."

    # ------------------------------------------------------------------ #
    # 16. Captura de tela
    # ------------------------------------------------------------------ #
    def take_screenshot(self) -> str:
        """Tira uma captura de tela e copia para a área de transferência."""
        path = self.os.take_screenshot()
        if path:
            return f"Captura de tela salva: {path}"
        return "Não foi possível tirar a captura de tela."

    # ------------------------------------------------------------------ #
    # 17. Recursos do sistema
    # ------------------------------------------------------------------ #
    def get_system_resources(self) -> str:
        """Retorna uso de CPU e RAM do sistema."""
        stats = self.os.get_system_stats()
        return f"CPU: {stats['cpu']:.1f}% | RAM: {stats['ram']:.1f}%"

    # ------------------------------------------------------------------ #
    # 18. Busca na web
    # ------------------------------------------------------------------ #
    def web_search(self, query: str, engine: str = "google") -> str:
        """Abre uma busca na web (google, youtube, github)."""
        self.os.web_search(query, engine)
        return f"Buscando '{query}' no {engine}."

    # ------------------------------------------------------------------ #
    # 19. Modo silencioso (stealth)
    # ------------------------------------------------------------------ #
    def set_stealth_mode(self, enabled: bool) -> str:
        """Ativa ou desativa o modo silencioso (sem TTS, apenas notificações)."""
        self.config.set("stealth_mode", bool(enabled))
        self.config.save()
        if self._stealth_callback is not None:
            try:
                self._stealth_callback(bool(enabled))
            except Exception:
                pass
        return f"Modo silencioso {'ativado' if enabled else 'desativado'}."

    # ------------------------------------------------------------------ #
    # 20. Executar rotina
    # ------------------------------------------------------------------ #
    def run_routine(self, routine_name: str) -> str:
        """Executa uma rotina cadastrada (passos sequenciais: open_app, open_workspace, play_spotify, start_pomodoro, web_search)."""
        routines = self.config.get("routines", {})
        steps = routines.get(routine_name)
        if not steps:
            return f"Rotina '{routine_name}' não encontrada."
        results = []
        for step in steps:
            action = step.get("action", "")
            if action == "open_app":
                results.append(self.open_application(step.get("app_name", "")))
            elif action == "open_workspace":
                results.append(self.open_workspace(step.get("workspace_name", ""), step.get("ide", "vscode")))
            elif action == "play_spotify":
                # Sem ``search_type`` explícito no JSON, deixa o SpotifySkill
                # detectar automaticamente (ex.: "supremacy playlist" -> playlist).
                results.append(self.play_spotify(step.get("query", ""), step.get("search_type") or ""))
            elif action == "start_pomodoro":
                results.append(self.control_pomodoro(
                    "start",
                    step.get("focus_minutes", 50),
                    step.get("break_minutes", 10),
                    step.get("cycles", 4),
                ))
            elif action == "web_search":
                results.append(self.web_search(step.get("query", ""), step.get("engine", "google")))
            else:
                results.append(f"Passo desconhecido na rotina: {action}")
        return "Rotina executada: " + " | ".join(results)

    # ------------------------------------------------------------------ #
    # Declaracoes para o Gemini (Function Calling)
    # ------------------------------------------------------------------ #
    def get_tools(self) -> List[types.Tool]:
        """Retorna a lista de declarações de ferramentas para o Gemini."""
        declarations = [
            types.FunctionDeclaration(
                name="control_media",
                description="Controla reprodução de mídia global (play/pause, próximo, anterior, mudo, volume).",
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={
                        "action": types.Schema(
                            type=types.Type.STRING,
                            description="play_pause, next, previous, volume_mute, volume_up ou volume_down",
                        )
                    },
                    required=["action"],
                ),
            ),
            types.FunctionDeclaration(
                name="play_spotify",
                description="Busca e toca música, artista, playlist ou álbum no Spotify.",
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={
                        "query": types.Schema(type=types.Type.STRING, description="texto de busca"),
                        "search_type": types.Schema(
                            type=types.Type.STRING,
                            description="track, artist, playlist ou album",
                        ),
                    },
                    required=["query"],
                ),
            ),
            types.FunctionDeclaration(
                name="get_current_datetime",
                description="Retorna a data e hora atual.",
                parameters=types.Schema(type=types.Type.OBJECT, properties={}),
            ),
            types.FunctionDeclaration(
                name="create_timer",
                description="Cria um timer nomeado com minutos e segundos.",
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={
                        "name": types.Schema(type=types.Type.STRING, description="nome do timer"),
                        "minutes": types.Schema(type=types.Type.NUMBER, description="minutos"),
                        "seconds": types.Schema(type=types.Type.INTEGER, description="segundos"),
                    },
                    required=["name"],
                ),
            ),
            types.FunctionDeclaration(
                name="get_timers_status",
                description="Lista todos os timers ativos e seus tempos restantes.",
                parameters=types.Schema(type=types.Type.OBJECT, properties={}),
            ),
            types.FunctionDeclaration(
                name="cancel_timer",
                description="Cancela um timer específico ou todos (name='todos').",
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={
                        "name": types.Schema(type=types.Type.STRING, description="nome do timer ou 'todos'"),
                    },
                ),
            ),
            types.FunctionDeclaration(
                name="control_stopwatch",
                description="Controla o cronômetro: start, pause, reset, status.",
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={"action": types.Schema(type=types.Type.STRING, description="start, pause, reset ou status")},
                    required=["action"],
                ),
            ),
            types.FunctionDeclaration(
                name="control_pomodoro",
                description="Controla o Pomodoro: start, stop, status.",
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={
                        "action": types.Schema(type=types.Type.STRING, description="start, stop ou status"),
                        "focus_minutes": types.Schema(type=types.Type.INTEGER, description="minutos de foco"),
                        "break_minutes": types.Schema(type=types.Type.INTEGER, description="minutos de pausa"),
                        "cycles": types.Schema(type=types.Type.INTEGER, description="quantidade de ciclos"),
                    },
                    required=["action"],
                ),
            ),
            types.FunctionDeclaration(
                name="open_application",
                description="Abre um aplicativo pelo nome (vscode, intellij, pycharm, dbeaver, pgadmin, firefox, chrome, spotify...).",
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={"app_name": types.Schema(type=types.Type.STRING, description="nome do aplicativo")},
                    required=["app_name"],
                ),
            ),
            types.FunctionDeclaration(
                name="open_game",
                description=(
                    "Abre um jogo ou launcher instalado pelo nome (Steam, Epic, Heroic, Lutris, "
                    "Riot, EA, Battle.net, Ubisoft, GOG, Xbox...). Cite a loja para desambiguar."
                ),
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={
                        "game_name": types.Schema(type=types.Type.STRING, description="nome do jogo"),
                        "store": types.Schema(
                            type=types.Type.STRING,
                            description="loja opcional: steam, epic, heroic, lutris, riot, ea, battlenet, ubisoft, gog, xbox",
                        ),
                    },
                    required=["game_name"],
                ),
            ),
            types.FunctionDeclaration(
                name="open_workspace",
                description="Abre um workspace cadastrado na IDE especificada.",
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={
                        "workspace_name": types.Schema(type=types.Type.STRING, description="nome do workspace"),
                        "ide": types.Schema(type=types.Type.STRING, description="IDE (vscode, intellij, pycharm...)"),
                    },
                    required=["workspace_name"],
                ),
            ),
            types.FunctionDeclaration(
                name="read_clipboard",
                description="Lê o texto da área de transferência (máximo 4000 caracteres).",
                parameters=types.Schema(type=types.Type.OBJECT, properties={}),
            ),
            types.FunctionDeclaration(
                name="save_quick_note",
                description="Salva uma nota rápida em Markdown com timestamp no arquivo de notas configurado.",
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={
                        "content": types.Schema(type=types.Type.STRING, description="conteúdo da nota"),
                        "title": types.Schema(type=types.Type.STRING, description="título opcional da nota"),
                    },
                    required=["content"],
                ),
            ),
            types.FunctionDeclaration(
                name="system_power_action",
                description="Executa ação de energia: lock, suspend, shutdown, restart, cancel_shutdown.",
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={
                        "action": types.Schema(type=types.Type.STRING, description="lock, suspend, shutdown, restart ou cancel_shutdown"),
                        "delay_minutes": types.Schema(type=types.Type.INTEGER, description="minutos de atraso"),
                    },
                    required=["action"],
                ),
            ),
            types.FunctionDeclaration(
                name="control_system_audio",
                description="Controla volume/mudo do sistema: mute, unmute, set, up, down.",
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={
                        "action": types.Schema(type=types.Type.STRING, description="mute, unmute, set, up ou down"),
                        "level": types.Schema(type=types.Type.INTEGER, description="nível de volume 0-100 para 'set'"),
                    },
                    required=["action"],
                ),
            ),
            types.FunctionDeclaration(
                name="toggle_microphone_mute",
                description="Controla o mute do microfone: mute, unmute ou toggle.",
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={"mode": types.Schema(type=types.Type.STRING, description="mute, unmute ou toggle")},
                ),
            ),
            types.FunctionDeclaration(
                name="take_screenshot",
                description="Tira uma captura de tela e copia para a área de transferência.",
                parameters=types.Schema(type=types.Type.OBJECT, properties={}),
            ),
            types.FunctionDeclaration(
                name="get_system_resources",
                description="Retorna uso de CPU e RAM do sistema.",
                parameters=types.Schema(type=types.Type.OBJECT, properties={}),
            ),
            types.FunctionDeclaration(
                name="web_search",
                description="Abre uma busca na web (google, youtube, github).",
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={
                        "query": types.Schema(type=types.Type.STRING, description="texto da busca"),
                        "engine": types.Schema(type=types.Type.STRING, description="google, youtube ou github"),
                    },
                    required=["query"],
                ),
            ),
            types.FunctionDeclaration(
                name="set_stealth_mode",
                description="Ativa ou desativa o modo silencioso (sem TTS, apenas notificações).",
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={"enabled": types.Schema(type=types.Type.BOOLEAN, description="true para ativar, false para desativar")},
                    required=["enabled"],
                ),
            ),
            types.FunctionDeclaration(
                name="run_routine",
                description="Executa uma rotina cadastrada (passos sequenciais: open_app, open_workspace, play_spotify, start_pomodoro, web_search).",
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={"routine_name": types.Schema(type=types.Type.STRING, description="nome da rotina")},
                    required=["routine_name"],
                ),
            ),
        ]
        return [types.Tool(function_declarations=declarations)]
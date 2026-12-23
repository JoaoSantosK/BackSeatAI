"""Testes das correções Riot/Epic (descoberta e lançamento), blindagem STT
contra Árabe/Persa e otimizações de latência do TTS — 100% executáveis no Linux.

Todos os testes usam mocks/fixtures temporárias e não tocam a rede nem abrem
processos/jogos reais.
"""
from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PySide6.QtWidgets import QApplication

from audio import audio_engine
from audio.audio_engine import (
    AudioEngine,
    TTS_MIN_SENTENCE_CHARS,
    _split_tts_sentences,
)
from audio.stt_client import (
    DeepgramSTT,
    GroqWhisperSTT,
    STTRouter,
    _safe_print,
    has_non_latin_script,
)
from core import game_launcher as gl
from skills.text_normalizer import expand_game_alias, is_known_game

APP = QApplication.instance() or QApplication([])


class _FakeConfig:
    """Config mínimo usado por AudioEngine/STT nos testes (nunca toca disco)."""

    def __init__(self, values=None):
        self._values = values or {}

    def get(self, key, default=None):
        return self._values.get(key, default)

    def resolve_vosk_model_path(self):
        return "models/vosk-model-small-pt-0.3"


# ---------------------------------------------------------------------------- #
# 1. Riot Client, Valorant e League of Legends
# ---------------------------------------------------------------------------- #
class RiotDiscoveryTests(unittest.TestCase):
    def test_extract_exe_path_with_forward_slashes(self):
        exe = gl._extract_exe_path(
            r"C:/Riot Games/Riot Client/RiotClientServices.exe --launch-product=valorant"
        )
        self.assertTrue(exe.endswith("RiotClientServices.exe"))
        self.assertNotIn("--launch-product", exe)

    def test_normalize_exe_path_converts_slashes_on_windows(self):
        with patch.object(gl.sys, "platform", "win32"):
            normalized = gl._normalize_exe_path("C:/Riot Games/Riot Client/RiotClientServices.exe")
        self.assertEqual(normalized, r"C:\Riot Games\Riot Client\RiotClientServices.exe")

    def test_riot_exe_from_installs_prefers_rc_live(self):
        exe = gl._riot_exe_from_installs(
            {"rc_live": r"C:\Riot Games\Riot Client\RiotClientServices.exe --x"}
        )
        self.assertEqual(exe, r"C:\Riot Games\Riot Client\RiotClientServices.exe")

    def test_installed_products_reads_associated_client(self):
        data = {
            "associated_client": {
                r"C:\Riot Games\League of Legends": r"C:\Riot Games\League of Legends\LeagueClient.exe",
                r"C:\Riot Games\VALORANT": r"C:\Riot Games\VALORANT\VALORANT.exe",
            }
        }
        products = gl._riot_installed_products(data)
        self.assertIn("league_of_legends", products)
        self.assertIn("valorant", products)

    def test_find_riot_client_empty_without_valid_install(self):
        with patch.object(
            gl, "_riot_installs_file", return_value=Path("/nonexistent/RiotClientInstalls.json")
        ), patch.object(gl.sys, "platform", "win32"):
            self.assertEqual(gl.find_riot_client(), "")

    def test_discover_riot_games_empty_when_client_missing(self):
        with patch.object(gl.sys, "platform", "win32"), patch.object(
            gl, "find_riot_client", return_value=""
        ):
            self.assertEqual(gl.discover_riot_games(), [])

    def test_discover_riot_games_exposes_riot_client_entry(self):
        exe = r"C:\Riot Games\Riot Client\RiotClientServices.exe"
        with patch.object(gl.sys, "platform", "win32"), patch.object(
            gl, "find_riot_client", return_value=exe
        ):
            entries = {e.app_id: e for e in gl.discover_riot_games()}
        self.assertEqual(entries["riot_client"].launch_args, ())
        self.assertEqual(entries["riot_client"].launch_target, exe)

    def test_discover_launchers_includes_riot_client(self):
        exe = r"C:\Riot Games\Riot Client\RiotClientServices.exe"
        with patch.object(gl.sys, "platform", "win32"), patch.object(
            gl, "find_riot_client", return_value=exe
        ):
            launchers = gl.discover_launchers()
        riot = [entry for entry in launchers if entry.store == "riot"]
        self.assertEqual(len(riot), 1)
        self.assertEqual(riot[0].launch_target, exe)
        self.assertEqual(riot[0].launch_args, ())

    def test_riot_aliases_expand(self):
        self.assertEqual(expand_game_alias("cliente riot"), "riot client")
        self.assertEqual(expand_game_alias("riot client"), "riot client")
        self.assertEqual(expand_game_alias("riot"), "riot client")
        self.assertTrue(is_known_game("cliente da riot"))


class RiotLaunchTests(unittest.TestCase):
    _EXE = r"C:\Riot Games\Riot Client\RiotClientServices.exe"

    def _entry(self, app_id, args):
        return gl.GameEntry(
            name="Valorant",
            store="riot",
            launch_kind="command",
            launch_target=self._EXE,
            launch_args=args,
            app_id=app_id,
        )

    def test_valorant_argv_is_exact_list(self):
        entry = self._entry("valorant", ("--launch-product=valorant", "--launch-patchline=live"))
        with patch.object(gl.subprocess, "Popen") as popen:
            self.assertTrue(gl.launch_game(entry))
        argv = popen.call_args.args[0]
        self.assertEqual(
            argv,
            [self._EXE, "--launch-product=valorant", "--launch-patchline=live"],
        )

    def test_league_argv_is_exact_list(self):
        entry = self._entry(
            "league_of_legends",
            ("--launch-product=league_of_legends", "--launch-patchline=live"),
        )
        with patch.object(gl.subprocess, "Popen") as popen:
            self.assertTrue(gl.launch_game(entry))
        argv = popen.call_args.args[0]
        self.assertEqual(
            argv,
            [self._EXE, "--launch-product=league_of_legends", "--launch-patchline=live"],
        )

    def test_riot_client_entry_has_no_launch_product(self):
        entries = {e.app_id: e for e in gl._riot_entries_from_exe("C:/Riot/RiotClientServices.exe")}
        self.assertEqual(entries["riot_client"].launch_args, ())
        self.assertEqual(
            entries["valorant"].launch_args,
            ("--launch-product=valorant", "--launch-patchline=live"),
        )


# ---------------------------------------------------------------------------- #
# 2. Epic Games — descoberta (BOM, DLC, LauncherInstalled.dat) e URI
# ---------------------------------------------------------------------------- #
class EpicDiscoveryTests(unittest.TestCase):
    def _write_item(self, directory: Path, name: str, data: dict, bom: bool = False) -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        item = directory / name
        payload = json.dumps(data).encode("utf-8")
        item.write_bytes((b"\xef\xbb\xbf" + payload) if bom else payload)
        return item

    def test_discover_reads_item_with_utf8_bom(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifests = Path(tmp) / "Manifests"
            self._write_item(
                manifests,
                "Fortnite.item",
                {
                    "AppName": "Fortnite",
                    "DisplayName": "Fortnite",
                    "CatalogNamespace": "fn",
                    "CatalogItemId": "abc",
                },
                bom=True,
            )
            with patch.object(gl, "_epic_manifests_dirs", return_value=[manifests]), patch.object(
                gl, "_epic_launcher_installed_paths", return_value=[Path(tmp) / "absent.dat"]
            ), patch.object(gl, "_epic_shortcut_dirs", return_value=[]):
                games = gl.discover_epic_games()
        self.assertEqual([g.name for g in games], ["Fortnite"])
        self.assertIn("fn%3Aabc%3AFortnite", games[0].launch_target)

    def test_main_game_absent_or_empty_is_not_discarded(self):
        self.assertIsNotNone(
            gl._epic_entry_from_data({"AppName": "Fortnite", "DisplayName": "Fortnite"})
        )
        self.assertIsNotNone(
            gl._epic_entry_from_data(
                {"AppName": "Fortnite", "DisplayName": "Fortnite", "MainGameAppName": ""}
            )
        )

    def test_dlc_with_distinct_main_game_is_filtered(self):
        self.assertIsNone(
            gl._epic_entry_from_data(
                {"AppName": "DLC", "DisplayName": "DLC", "MainGameAppName": "Base"}
            )
        )

    def test_incomplete_install_kept_when_installed_on_disk(self):
        with tempfile.TemporaryDirectory() as tmp:
            entry = gl._epic_entry_from_data(
                {
                    "AppName": "Fortnite",
                    "DisplayName": "Fortnite",
                    "bIsIncompleteInstall": True,
                    "InstallLocation": tmp,
                }
            )
        self.assertIsNotNone(entry)
        # Sem LaunchExecutable e sem pasta existente: descartado.
        self.assertIsNone(
            gl._epic_entry_from_data(
                {"AppName": "Fortnite", "DisplayName": "Fortnite", "bIsIncompleteInstall": True}
            )
        )

    def test_launcher_installed_maps_internal_appnames(self):
        data = {
            "InstallationList": [
                {"AppName": "Sugar", "NamespaceId": "ns", "ItemId": "it", "InstallLocation": r"C:\Epic\RocketLeague"},
                {"AppName": "Fortnite", "InstallLocation": r"C:\Epic\Fortnite"},
            ]
        }
        entries = {e.app_id: e for e in gl._epic_entries_from_launcher_installed(data)}
        self.assertEqual(entries["Sugar"].name, "Rocket League")
        self.assertEqual(entries["Fortnite"].name, "Fortnite")

    def test_discover_merges_launcher_installed_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            dat = Path(tmp) / "LauncherInstalled.dat"
            payload = json.dumps(
                {
                    "InstallationList": [
                        {"AppName": "Sugar", "NamespaceId": "ns", "ItemId": "it", "InstallLocation": r"C:\Epic\RL"},
                        {"AppName": "Fortnite", "InstallLocation": r"C:\Epic\Fortnite"},
                    ]
                }
            ).encode("utf-8")
            dat.write_bytes(b"\xef\xbb\xbf" + payload)
            with patch.object(gl, "_epic_manifests_dirs", return_value=[]), patch.object(
                gl, "_epic_launcher_installed_paths", return_value=[dat]
            ), patch.object(gl, "_epic_shortcut_dirs", return_value=[]):
                games = gl.discover_epic_games()
        names = {g.name for g in games}
        self.assertIn("Rocket League", names)
        self.assertIn("Fortnite", names)

    def test_epic_uri_full_and_simple_fallback(self):
        full = gl._epic_entry_from_data(
            {
                "AppName": "Fortnite",
                "DisplayName": "Fortnite",
                "CatalogNamespace": "fn",
                "CatalogItemId": "abc",
            }
        )
        self.assertEqual(
            full.launch_target,
            "com.epicgames.launcher://apps/fn%3Aabc%3AFortnite?action=launch&silent=true",
        )
        simple = gl._epic_entry_from_data(
            {"AppName": "RocketLeague", "DisplayName": "Rocket League"}
        )
        self.assertEqual(
            simple.launch_target,
            "com.epicgames.launcher://apps/RocketLeague?action=launch&silent=true",
        )

    def test_epic_aliases_expand(self):
        self.assertEqual(expand_game_alias("rocket league"), "rocket league")
        self.assertEqual(expand_game_alias("rocket ligue"), "rocket league")
        self.assertEqual(expand_game_alias("roquet league"), "rocket league")
        self.assertEqual(expand_game_alias("rl"), "rocket league")
        self.assertEqual(expand_game_alias("fortnite"), "fortnite")
        self.assertTrue(is_known_game("rocket league"))



# ---------------------------------------------------------------------------- #
# 3. STT — blindagem contra Árabe/Persa e respeito a stt_auto_language
# ---------------------------------------------------------------------------- #
class NonLatinGuardTests(unittest.TestCase):
    def test_has_non_latin_script_covers_arabic_persian_and_forms(self):
        for sample in ("ما دوش تودو", "پژگ", "\uFB50", "\uFEFF", "\u0410", "\uAC00", "\u4E00"):
            with self.subTest(sample=repr(sample)):
                self.assertTrue(has_non_latin_script(sample))
        self.assertFalse(has_non_latin_script("abrir VS Code"))
        self.assertFalse(has_non_latin_script("modo estudo"))

    def test_groq_static_helper_delegates(self):
        self.assertTrue(GroqWhisperSTT._has_non_latin_script("پژگ"))
        self.assertFalse(GroqWhisperSTT._has_non_latin_script("abrir steam"))


class _SttConfig:
    def __init__(self, values):
        self._values = values

    def get(self, key, default=None):
        return self._values.get(key, default)

    def resolve_vosk_model_path(self):
        return "models/vosk-model-small-pt-0.3"


class STTRouterGuardTests(unittest.TestCase):
    def test_router_discards_non_latin_and_falls_back_to_vosk(self):
        router = STTRouter(_SttConfig({"groq_api_key": "k", "stt_provider": "groq"}))
        router.groq.transcribe = lambda wav, fallback_offline=True: "ما دوش تودو"
        router.groq._transcribe_vosk = lambda wav: "abrir steam"
        self.assertEqual(router.transcribe(b"wav"), "abrir steam")

    def test_router_returns_none_when_vosk_unavailable(self):
        router = STTRouter(_SttConfig({"groq_api_key": "k", "stt_provider": "groq"}))
        router.groq.transcribe = lambda wav, fallback_offline=True: "ما دوش تودو"
        router.groq._transcribe_vosk = lambda wav: None
        self.assertIsNone(router.transcribe(b"wav"))

    def test_router_never_returns_non_latin(self):
        router = STTRouter(_SttConfig({"deepgram_api_key": "k", "stt_provider": "deepgram"}))
        router.deepgram.transcribe = lambda wav: "ما دوش"
        router.groq._transcribe_vosk = lambda wav: None
        result = router.transcribe(b"wav")
        self.assertIsNone(result)
        self.assertNotEqual(result, "ما دوش")

    def test_router_does_not_call_vosk_when_no_provider_leaked(self):
        router = STTRouter(_SttConfig({"stt_provider": "auto"}))
        called = {"n": 0}

        def fake_vosk(_wav):
            called["n"] += 1
            return "x"

        router.groq._transcribe_vosk = fake_vosk
        self.assertIsNone(router.transcribe(b"wav"))
        self.assertEqual(called["n"], 0)



class DeepgramLanguageTests(unittest.TestCase):
    @staticmethod
    def _response(text):
        class Response:
            def raise_for_status(self):
                return None

            def json(self):
                return {"results": {"channels": [{"alternatives": [{"transcript": text}]}]}}

        return Response()

    def test_default_sends_pt_br(self):
        stt = DeepgramSTT(_SttConfig({"deepgram_api_key": "k", "stt_auto_language": False}))
        with patch.object(stt._session, "post", return_value=self._response("abrir steam")) as post:
            stt.transcribe(b"wav")
        self.assertEqual(dict(post.call_args.kwargs["params"])["language"], "pt-BR")

    def test_auto_language_sends_multi(self):
        stt = DeepgramSTT(_SttConfig({"deepgram_api_key": "k", "stt_auto_language": True}))
        with patch.object(stt._session, "post", return_value=self._response("abrir steam")) as post:
            stt.transcribe(b"wav")
        self.assertEqual(dict(post.call_args.kwargs["params"])["language"], "multi")

    def test_auto_language_retries_in_pt_br_on_non_latin(self):
        stt = DeepgramSTT(_SttConfig({"deepgram_api_key": "k", "stt_auto_language": True}))
        responses = [self._response("ما دوش"), self._response("abrir steam")]
        with patch.object(stt._session, "post", side_effect=responses) as post:
            result = stt.transcribe(b"wav")
        self.assertEqual(result, "abrir steam")
        self.assertEqual(dict(post.call_args.kwargs["params"])["language"], "pt-BR")


class GroqLanguageTests(unittest.TestCase):
    @staticmethod
    def _response(text):
        class Response:
            def raise_for_status(self):
                return None

            def json(self):
                return {"text": text}

        return Response()

    def test_default_locks_language_to_pt(self):
        stt = GroqWhisperSTT(
            _SttConfig({"groq_api_key": "k", "groq_whisper_model": "whisper-large-v3-turbo"})
        )
        with patch.object(stt._session, "post", return_value=self._response("abrir steam")) as post:
            stt.transcribe(b"wav", fallback_offline=False)
        self.assertEqual(post.call_args.kwargs["data"]["language"], "pt")

    def test_auto_language_retries_in_pt_on_non_latin(self):
        stt = GroqWhisperSTT(
            _SttConfig(
                {
                    "groq_api_key": "k",
                    "groq_whisper_model": "whisper-large-v3-turbo",
                    "stt_auto_language": True,
                }
            )
        )
        responses = [self._response("ما دوش"), self._response("abrir steam")]
        languages = []

        def fake_post(*_args, **kwargs):
            languages.append(kwargs["data"].get("language"))
            return responses[len(languages) - 1]

        with patch.object(stt._session, "post", side_effect=fake_post):
            result = stt.transcribe(b"wav", fallback_offline=False)
        self.assertEqual(result, "abrir steam")
        self.assertIsNone(languages[0])
        self.assertEqual(languages[1], "pt")

    def test_persistent_non_latin_falls_back_to_vosk(self):
        stt = GroqWhisperSTT(
            _SttConfig(
                {
                    "groq_api_key": "k",
                    "groq_whisper_model": "whisper-large-v3-turbo",
                    "stt_auto_language": True,
                }
            )
        )
        stt._transcribe_vosk = lambda wav: "abrir steam"
        with patch.object(stt._session, "post", return_value=self._response("ما دوش")):
            result = stt.transcribe(b"wav", fallback_offline=True)
        self.assertEqual(result, "abrir steam")



# ---------------------------------------------------------------------------- #
# 3b. STT — regressão de encoding cp1252 (reproduz o Windows CI no Linux)
# ---------------------------------------------------------------------------- #
class Cp1252LogEncodingTests(unittest.TestCase):
    """O ``sys.stdout`` do Windows usa ``cp1252``; imprimir ``repr`` de uma
    transcrição Árabe/Persa dispara
    ``UnicodeEncodeError: 'charmap' codec can't encode characters`` e derrubava o
    descarte de transcrição. Estes testes forçam um ``stdout`` estrito em
    ``cp1252`` (100% no Linux) e exigem que o descarte continue funcionando e
    retornando o valor correto (fallback Vosk ou ``None``) sem jamais estourar
    ``UnicodeEncodeError``.
    """

    _ARABIC = "سلام عربي"
    _PERSIAN = "خوش آمدید"

    @staticmethod
    def _cp1252_stdout():
        """``stdout`` estrito em ``cp1252``, como no runner Windows do Actions."""
        return io.TextIOWrapper(io.BytesIO(), encoding="cp1252", errors="strict")

    @staticmethod
    def _groq_response(text):
        class Response:
            def raise_for_status(self):
                return None

            def json(self):
                return {"text": text}

        return Response()

    @staticmethod
    def _deepgram_response(text):
        class Response:
            def raise_for_status(self):
                return None

            def json(self):
                return {"results": {"channels": [{"alternatives": [{"transcript": text}]}]}}

        return Response()

    def test_cp1252_stdout_really_rejects_arabic(self):
        """Sanidade do harness: cp1252 estrito precisa rejeitar o Árabe; caso
        contrário o teste não reproduziria o bug observado no Windows."""
        stream = self._cp1252_stdout()
        with self.assertRaises(UnicodeEncodeError):
            with redirect_stdout(stream):
                print(self._ARABIC, flush=True)

    def test_safe_print_helper_survives_cp1252(self):
        """``_safe_print`` não pode lançar nem com ``repr`` (que preserva os
        codepoints Árabes), degradando a mensagem com ``errors="replace"``."""
        stream = self._cp1252_stdout()
        with redirect_stdout(stream):
            _safe_print(f"[STT] descarte repr: {self._ARABIC!r}")
            _safe_print(f"[STT] descarte ascii: {self._ARABIC!a}")
            stream.flush()
        self.assertFalse(stream.closed)

    def test_groq_discard_without_retry_survives_cp1252_stdout(self):
        stt = GroqWhisperSTT(_SttConfig({"groq_api_key": "k"}))
        stt._transcribe_vosk = lambda wav: "abrir steam"
        stream = self._cp1252_stdout()
        with patch.object(stt._session, "post", return_value=self._groq_response(self._ARABIC)):
            with redirect_stdout(stream):
                result = stt.transcribe(b"wav", fallback_offline=True)
                stream.flush()
        self.assertEqual(result, "abrir steam")

    def test_groq_persistent_retry_discard_survives_cp1252_stdout(self):
        stt = GroqWhisperSTT(_SttConfig({"groq_api_key": "k", "stt_auto_language": True}))
        stt._transcribe_vosk = lambda wav: "abrir steam"
        stream = self._cp1252_stdout()
        with patch.object(stt._session, "post", return_value=self._groq_response(self._ARABIC)):
            with redirect_stdout(stream):
                result = stt.transcribe(b"wav", fallback_offline=True)
                stream.flush()
        self.assertEqual(result, "abrir steam")

    def test_groq_persistent_discard_without_offline_returns_none_under_cp1252(self):
        stt = GroqWhisperSTT(_SttConfig({"groq_api_key": "k", "stt_auto_language": True}))
        stream = self._cp1252_stdout()
        with patch.object(stt._session, "post", return_value=self._groq_response(self._PERSIAN)):
            with redirect_stdout(stream):
                result = stt.transcribe(b"wav", fallback_offline=False)
                stream.flush()
        self.assertIsNone(result)

    def test_deepgram_discard_survives_cp1252_stdout(self):
        stt = DeepgramSTT(_SttConfig({"deepgram_api_key": "k"}))
        stream = self._cp1252_stdout()
        with patch.object(stt._session, "post", return_value=self._deepgram_response(self._ARABIC)):
            with redirect_stdout(stream):
                result = stt.transcribe(b"wav")
                stream.flush()
        self.assertIsNone(result)

    def test_deepgram_persistent_retry_discard_survives_cp1252_stdout(self):
        stt = DeepgramSTT(_SttConfig({"deepgram_api_key": "k", "stt_auto_language": True}))
        stream = self._cp1252_stdout()
        with patch.object(stt._session, "post", return_value=self._deepgram_response(self._PERSIAN)):
            with redirect_stdout(stream):
                result = stt.transcribe(b"wav")
                stream.flush()
        self.assertIsNone(result)

    def test_router_real_provider_discard_survives_cp1252_stdout(self):
        """Router com provider real (Deepgram) descartando o Árabe interno."""
        router = STTRouter(_SttConfig({"deepgram_api_key": "k", "stt_provider": "deepgram"}))
        stream = self._cp1252_stdout()
        with patch.object(
            router.deepgram._session, "post", return_value=self._deepgram_response(self._ARABIC)
        ):
            with redirect_stdout(stream):
                result = router.transcribe(b"wav")
                stream.flush()
        self.assertIsNone(result)

    def test_router_vosk_fallback_survives_cp1252_stdout(self):
        router = STTRouter(_SttConfig({"groq_api_key": "k", "stt_provider": "groq"}))
        router.groq.transcribe = lambda wav, fallback_offline=True: self._ARABIC
        router.groq._transcribe_vosk = lambda wav: "abrir steam"
        stream = self._cp1252_stdout()
        with redirect_stdout(stream):
            result = router.transcribe(b"wav")
            stream.flush()
        self.assertEqual(result, "abrir steam")

    def test_latin_text_with_unsupported_glyph_survives_cp1252_stdout(self):
        """Glifo fora do cp1252 (emoji) no log 'Bruto' também não pode quebrar."""
        stt = GroqWhisperSTT(_SttConfig({"groq_api_key": "k"}))
        stream = self._cp1252_stdout()
        with patch.object(stt._session, "post", return_value=self._groq_response("abrir steam ☕")):
            with redirect_stdout(stream):
                result = stt.transcribe(b"wav", fallback_offline=False)
                stream.flush()
        self.assertEqual(result, "abrir steam ☕")

# ---------------------------------------------------------------------------- #
# 4. TTS — split de frases, decode em memória, cache LRU e pipelining
# ---------------------------------------------------------------------------- #
class TtsSentenceSplitTests(unittest.TestCase):
    def test_short_text_is_single_block(self):
        self.assertEqual(_split_tts_sentences("Abrindo Steam"), ["Abrindo Steam"])
        self.assertEqual(_split_tts_sentences(""), [])

    def test_long_text_splits_preserving_punctuation_without_tiny_fragments(self):
        text = (
            "Esta é a primeira frase do teste de pipelining. "
            "Aqui vem a segunda frase completa também. "
            "E finalmente a terceira frase do texto."
        )
        parts = _split_tts_sentences(text)
        self.assertGreaterEqual(len(parts), 2)
        for part in parts:
            self.assertGreaterEqual(len(part), TTS_MIN_SENTENCE_CHARS)
        self.assertTrue(any(part.endswith(".") for part in parts))
        # Nenhum conteúdo é perdido (pontuação mantida).
        self.assertEqual(" ".join(parts).replace(" ", ""), text.replace(" ", ""))

    def test_tiny_fragments_are_merged(self):
        text = "Ok. " + ("Esta é uma frase longa o suficiente para não ser agrupada. ") * 2
        parts = _split_tts_sentences(text)
        self.assertTrue(all(len(part) >= TTS_MIN_SENTENCE_CHARS for part in parts))


class TtsDecodeTests(unittest.TestCase):
    def test_decode_bytes_uses_memory_without_temp_file(self):
        class Decoded:
            samples = np.arange(8, dtype=np.int16).tobytes()
            nchannels = 1
            sample_rate = 24000

        with patch.object(
            audio_engine.miniaudio, "decode", return_value=Decoded()
        ) as dec, patch.object(
            audio_engine.tempfile,
            "NamedTemporaryFile",
            side_effect=AssertionError("não deve criar temp file em disco"),
        ):
            result = AudioEngine._decode_tts_bytes(b"mp3-bytes")
        self.assertIsNotNone(result)
        samples, rate = result
        self.assertEqual(rate, 24000)
        self.assertEqual(samples.tolist(), list(range(8)))
        dec.assert_called_once()

    def test_decode_bytes_falls_back_to_disk_when_memory_fails(self):
        class Decoded:
            samples = np.zeros(4, dtype=np.int16).tobytes()
            nchannels = 1
            sample_rate = 16000

        with patch.object(
            audio_engine.miniaudio, "decode", side_effect=RuntimeError("boom")
        ), patch.object(
            audio_engine.miniaudio, "decode_file", return_value=Decoded()
        ) as dec_file:
            result = AudioEngine._decode_tts_bytes(b"mp3")
        self.assertIsNotNone(result)
        dec_file.assert_called_once()
        self.assertFalse(result[0].size == 0)



class TtsCacheTests(unittest.TestCase):
    def _engine(self):
        return AudioEngine(_FakeConfig())

    def test_cache_hit_skips_synthesizer(self):
        engine = self._engine()
        engine._tts_cache_put(
            engine._tts_cache_key("Abrindo Steam", "v", "+0%", "+0Hz"),
            (np.ones(160, dtype=np.int16), 24000),
        )
        with patch.object(
            audio_engine.edge_tts,
            "Communicate",
            side_effect=AssertionError("cache hit não deve chamar edge-tts"),
        ):
            result = engine._synthesize_sentence("Abrindo Steam", "v", "+0%", "+0Hz", "fb", 0)
        self.assertIsNotNone(result)
        self.assertEqual(result[1], 24000)

    def test_second_call_hits_cache(self):
        engine = self._engine()
        constructed = []

        class FakeCommunicate:
            def __init__(self, *args, **kwargs):
                constructed.append(args)

            async def stream(self):
                yield {"type": "audio", "data": b"fake-mp3"}

        class FakeDecoded:
            samples = np.zeros(320, dtype=np.int16).tobytes()
            nchannels = 1
            sample_rate = 24000

        with patch.object(audio_engine.edge_tts, "Communicate", FakeCommunicate), patch.object(
            audio_engine, "miniaudio"
        ) as fake_miniaudio:
            fake_miniaudio.SampleFormat.SIGNED16 = 2
            fake_miniaudio.decode.return_value = FakeDecoded()
            first = engine._synthesize_sentence("Abrindo Steam", "v", "+0%", "+0Hz", "fb", 0)
            second = engine._synthesize_sentence("Abrindo Steam", "v", "+0%", "+0Hz", "fb", 0)
        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        # edge-tts foi usado apenas uma vez; a 2ª chamada veio do cache.
        self.assertEqual(len(constructed), 1)

    def test_reload_engines_clears_cache(self):
        engine = self._engine()
        engine._tts_cache_put(("x", "v", "r", "p"), (np.zeros(2, dtype=np.int16), 8000))
        self.assertEqual(len(engine._tts_cache), 1)
        with patch.object(engine, "_wake_reload_requested"):
            engine.reload_engines()
        self.assertEqual(len(engine._tts_cache), 0)


class TtsPipelineTests(unittest.TestCase):
    _LONG = (
        "Esta é a primeira frase do teste de pipelining. "
        "Aqui vem a segunda frase completa também. "
        "E finalmente a terceira frase do texto."
    )

    def _engine(self):
        return AudioEngine(_FakeConfig())

    def test_multiple_sentences_are_played_sequentially(self):
        engine = self._engine()
        played = []

        def fake_synth(text, voice, rate, pitch, fallback, generation):
            return (np.zeros(160, dtype=np.int16), 24000)

        with patch.object(engine, "_synthesize_sentence", side_effect=fake_synth), patch.object(
            audio_engine.sd, "play", side_effect=lambda *_a, **_k: played.append(1)
        ), patch.object(audio_engine.sd, "get_stream", return_value=None), patch.object(
            audio_engine.sd, "stop"
        ), patch.object(engine, "_reset_wake_detector"), patch.object(
            engine, "_discard_queued_audio"
        ):
            engine._tts_thread(self._LONG, open_follow_up=False, generation=0)
        self.assertEqual(len(played), len(_split_tts_sentences(self._LONG)))

    def test_stale_generation_cancels_before_synthesis(self):
        engine = self._engine()
        engine._tts_generation = 5
        with patch.object(engine, "_synthesize_sentence") as synth, patch.object(
            audio_engine.sd, "play"
        ) as play:
            engine._tts_thread(self._LONG, open_follow_up=False, generation=0)
        synth.assert_not_called()
        play.assert_not_called()


if __name__ == "__main__":
    unittest.main()


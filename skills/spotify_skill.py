from __future__ import annotations

import re
import webbrowser
from typing import Optional

import spotipy
from spotipy.oauth2 import SpotifyOAuth


class SpotifySkill:
    """Controla o Spotify via Spotipy (Premium) com fallback para URI spotify: no desktop."""

    def __init__(self, config_manager, os_adapter):
        self.config = config_manager
        self.os = os_adapter
        self._sp: Optional[spotipy.Spotify] = None
        self._oauth: Optional[SpotifyOAuth] = None

    # ------------------------------------------------------------------ #
    # Cliente
    # ------------------------------------------------------------------ #
    def reset_client(self) -> None:
        self._sp = None
        self._oauth = None
        cfg = self.config.get("spotify", {})
        client_id = cfg.get("client_id", "")
        client_secret = cfg.get("client_secret", "")
        redirect_uri = cfg.get("redirect_uri", "http://127.0.0.1:8888/callback")
        if client_id and client_secret:
            try:
                self._oauth = SpotifyOAuth(
                    client_id=client_id,
                    client_secret=client_secret,
                    redirect_uri=redirect_uri,
                    scope="user-read-playback-state user-modify-playback-state",
                    cache_path=".spotify_cache",
                )
                self._sp = spotipy.Spotify(auth_manager=self._oauth)
            except Exception:
                self._sp = None
                self._oauth = None

    # ------------------------------------------------------------------ #
    # Reproducao
    # ------------------------------------------------------------------ #
    def play(self, query: str, search_type: str = "") -> str:
        query = str(query or "").strip()
        # search_type vazio ("") = automático: prioriza playlist quando a query
        # cita "playlist" (ex.: "supremacy playlist"). Um search_type explícito
        # vindo do JSON da rotina ou do Gemini é sempre respeitado.
        requested = str(search_type or "").strip().lower()
        if requested not in {"track", "artist", "album", "playlist"}:
            requested = ""
        if not requested:
            requested = "playlist" if "playlist" in query.lower() else "track"
        if requested == "playlist":
            stripped = re.sub(r"\bplaylists?\b", "", query, flags=re.IGNORECASE).strip()
            if stripped:
                query = stripped
        search_type = requested

        if self._sp is not None:
            try:
                result = self._sp.search(q=query, type=search_type, limit=1)
                items_key = f"{search_type}s"
                items = result.get(items_key, {}).get("items", [])
                if not items:
                    return f"Nenhum {search_type} encontrado para '{query}'."
                item = items[0]
                uri = item["uri"]
                name = item.get("name", query)
                artist = ""
                if search_type == "track":
                    artists = item.get("artists", [])
                    if artists:
                        artist = artists[0].get("name", "")
                self._sp.start_playback(uris=[uri])
                return f"Tocando no Spotify: {name}" + (f" - {artist}" if artist else "")
            except Exception as exc:
                return f"Erro no Spotify: {exc}. Abrindo no app desktop..."

        # Fallback: abre no app desktop do Spotify
        self.os.open_url(f"spotify:search:{query}")
        return f"Pesquisando '{query}' no Spotify (app desktop)."

    def open_url(self, url: str) -> None:
        self.os.open_url(url)
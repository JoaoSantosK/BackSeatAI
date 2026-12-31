"""Popup de criação/edição de rotina (aba Rotinas — v1.4.0).

``RoutineEditorDialog`` é um ``QDialog`` modal no mesmo tema escuro de alto
contraste (monochrome/neon) do ``SettingsDialog`` e concentra:

* **Nome / gatilho** da rotina (ex.: ``"Estudo"``, ``"Trabalho"``), obrigatório
  e único (case-insensitive);
* seção **Apps** dinâmica com teto estrito de :data:`MAX_ROUTINE_APPS` (8);
* seção **Abas / Sites** dinâmica com teto estrito de :data:`MAX_ROUTINE_TABS`
  (6), aceitando **nome simples** (``"netflix"``) **ou** **URL**
  (``"https://github.com/a/b"``), com dica visual pedindo a URL completa;
* validação inline (sem ``QMessageBox`` modal) para ficar 100% testável em
  ``QT_QPA_PLATFORM=offscreen``.
"""

from __future__ import annotations

from typing import Iterable, Sequence

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from core.theme import SETTINGS_DIALOG_QSS
from skills.routines import (
    MAX_ROUTINE_APPS,
    MAX_ROUTINE_TABS,
    is_browser_app,
    normalize_routine_name,
)
from skills.text_normalizer import canonicalize_app_name

_ERROR_STYLE = "color:#EF4444; font-size:11px;"
_HINT_STYLE = "color:#A1A1AA; font-size:11px;"
_BADGE_STYLE = "color:#09090B; background:#FFFFFF; border-radius:4px; padding:1px 6px; font-size:10px;"


class RoutineEditorDialog(QDialog):
    """Diálogo modal de criação/edição de uma rotina (apps + abas)."""

    def __init__(
        self,
        parent=None,
        name: str = "",
        data: dict | None = None,
        existing_names: Sequence[str] = (),
        app_suggestions: Iterable[str] = (),
    ) -> None:
        super().__init__(parent)
        self._existing_names = [str(item) for item in (existing_names or []) if str(item).strip()]
        self._original_name = str(name or "").strip()
        self._app_suggestions = self._build_suggestions(app_suggestions)
        # Linhas dinâmicas: (widget_da_linha, campo_de_edicao[, selo]).
        self._app_rows: list[tuple[QWidget, QComboBox, QLabel]] = []
        self._tab_rows: list[tuple[QWidget, QLineEdit]] = []

        self.setWindowTitle("Editar Rotina" if self._original_name else "Nova Rotina")
        self.setStyleSheet(SETTINGS_DIALOG_QSS)
        self.setMinimumSize(620, 560)
        self._build_ui()

        data = data or {}
        self.edt_name.setText(self._original_name)
        for app in data.get("apps") or []:
            self._add_app_row(str(app))
        for tab in data.get("tabs") or []:
            self._add_tab_row(str(tab))
        self._refresh_counters()
        self._validate()

    # ------------------------------------------------------------------ #
    # Construção da UI
    # ------------------------------------------------------------------ #
    @staticmethod
    def _suggestion_key(text: str) -> str:
        """Chave de dedupe: colapsa ``chrome`` / ``Google Chrome`` / ``com.google.Chrome``."""
        raw = str(text or "").strip()
        if not raw:
            return ""
        candidate = raw
        if " " not in raw and "." in raw:
            candidate = raw.rsplit(".", 1)[-1]
        try:
            canonical = canonicalize_app_name(candidate)
        except Exception:
            canonical = candidate
        return normalize_routine_name(canonical) or normalize_routine_name(raw)

    @staticmethod
    def _build_suggestions(app_suggestions: Iterable[str]) -> list[str]:
        """Sugestões do seletor de Apps: navegadores primeiro, depois descobertos.

        Deduplica por chave canônica normalizada preservando o primeiro rótulo
        legível — o texto escolhido é exatamente o que vai para o ``config``.
        """
        ordered: list[str] = ["firefox", "chrome", "edge", "brave", "opera", "vivaldi"]
        seen = {RoutineEditorDialog._suggestion_key(item) for item in ordered}
        for item in app_suggestions or ():
            text = str(item or "").strip()
            key = RoutineEditorDialog._suggestion_key(text)
            if not text or key in seen:
                continue
            seen.add(key)
            ordered.append(text)
        return ordered

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(10)

        name_group = QGroupBox("Rotina")
        name_layout = QVBoxLayout(name_group)
        self.edt_name = QLineEdit()
        self.edt_name.setPlaceholderText("Nome / gatilho (ex.: Estudo, Trabalho)")
        self.edt_name.textChanged.connect(self._on_changed)
        name_layout.addWidget(self.edt_name)
        help_name = QLabel('Fale o nome para ativar: "ativa o modo Estudo", "inicia rotina Trabalho".')
        help_name.setStyleSheet(_HINT_STYLE)
        help_name.setWordWrap(True)
        name_layout.addWidget(help_name)
        root.addWidget(name_group)

        content = QWidget()
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.setSpacing(10)

        # --- Apps ------------------------------------------------------- #
        apps_group = QGroupBox(f"Apps (máx. {MAX_ROUTINE_APPS})")
        apps_layout = QVBoxLayout(apps_group)
        apps_hint = QLabel(
            "O 1º navegador da lista recebe as abas/sites da rotina. "
            "Escolha da lista ou digite o nome/caminho do app."
        )
        apps_hint.setStyleSheet(_HINT_STYLE)
        apps_hint.setWordWrap(True)
        apps_layout.addWidget(apps_hint)
        self._apps_rows_layout = QVBoxLayout()
        self._apps_rows_layout.setSpacing(6)
        apps_layout.addLayout(self._apps_rows_layout)
        apps_footer = QHBoxLayout()
        self.btn_add_app = QPushButton("+ Adicionar App")
        self.btn_add_app.setCursor(Qt.PointingHandCursor)
        self.btn_add_app.clicked.connect(lambda: self._add_app_row(""))
        apps_footer.addWidget(self.btn_add_app)
        apps_footer.addStretch()
        self.lbl_app_counter = QLabel(f"0/{MAX_ROUTINE_APPS}")
        self.lbl_app_counter.setStyleSheet(_HINT_STYLE)
        apps_footer.addWidget(self.lbl_app_counter)
        apps_layout.addLayout(apps_footer)
        content_layout.addWidget(apps_group)

        # --- Abas / Sites ----------------------------------------------- #
        tabs_group = QGroupBox(f"Abas / Sites (máx. {MAX_ROUTINE_TABS})")
        tabs_layout = QVBoxLayout(tabs_group)
        self._tabs_rows_layout = QVBoxLayout()
        self._tabs_rows_layout.setSpacing(6)
        tabs_layout.addLayout(self._tabs_rows_layout)
        tabs_footer = QHBoxLayout()
        self.btn_add_tab = QPushButton("+ Adicionar Aba")
        self.btn_add_tab.setCursor(Qt.PointingHandCursor)
        self.btn_add_tab.clicked.connect(lambda: self._add_tab_row(""))
        tabs_footer.addWidget(self.btn_add_tab)
        tabs_footer.addStretch()
        self.lbl_tab_counter = QLabel(f"0/{MAX_ROUTINE_TABS}")
        self.lbl_tab_counter.setStyleSheet(_HINT_STYLE)
        tabs_footer.addWidget(self.lbl_tab_counter)
        tabs_layout.addLayout(tabs_footer)
        self.lbl_tabs_help = QLabel(
            "Dica: cole a URL completa (ex.: https://github.com/seu-projeto) para abrir exatamente a página. "
            "Nomes simples como netflix abrem a home do site."
        )
        self.lbl_tabs_help.setStyleSheet(_HINT_STYLE)
        self.lbl_tabs_help.setWordWrap(True)
        tabs_layout.addWidget(self.lbl_tabs_help)
        content_layout.addWidget(tabs_group)

        content_layout.addStretch()
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        scroll.setWidget(content)
        root.addWidget(scroll, 1)

        self.lbl_error = QLabel("")
        self.lbl_error.setStyleSheet(_ERROR_STYLE)
        self.lbl_error.setWordWrap(True)
        root.addWidget(self.lbl_error)

        self.buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        save_button = self.buttons.button(QDialogButtonBox.Save)
        if save_button is not None:
            self.btn_save = save_button
            save_button.setStyleSheet(
                "QPushButton { background:#FFFFFF; color:#09090B; border:1px solid #FFFFFF; "
                "border-radius:5px; padding:6px 14px; font-weight:600; } "
                "QPushButton:hover { background:#FFFFFF; color:#09090B; border-color:#FFFFFF; } "
                "QPushButton:disabled { background:#16161A; color:#6E6E7A; border:1px dashed #2B2B33; }"
            )
        else:  # pragma: no cover - Qt sempre cria o botão Save
            self.btn_save = QPushButton("Salvar")
        # Enter no nome/URL nunca deve fechar o diálogo por acidente.
        for button in self.buttons.buttons():
            button.setAutoDefault(False)
            button.setDefault(False)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        root.addWidget(self.buttons)

    # ------------------------------------------------------------------ #
    # Linhas dinâmicas (Apps / Abas)
    # ------------------------------------------------------------------ #
    def _new_row(self, container_layout: QVBoxLayout) -> tuple[QWidget, QHBoxLayout]:
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        container_layout.addWidget(row)
        return row, layout

    def _add_app_row(self, value: str = "") -> QComboBox | None:
        """Adiciona uma linha de App (respeitando ``MAX_ROUTINE_APPS``)."""
        if len(self._app_rows) >= MAX_ROUTINE_APPS:
            self._refresh_counters()
            return None
        row, layout = self._new_row(self._apps_rows_layout)
        combo = QComboBox()
        combo.setEditable(True)
        combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        combo.addItems(self._app_suggestions)
        combo.setCurrentText(str(value or ""))
        if combo.lineEdit() is not None:
            combo.lineEdit().setPlaceholderText("ex.: firefox, vscode, /usr/bin/code")
        combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        combo.currentTextChanged.connect(lambda *_: self._on_changed())
        layout.addWidget(combo, 1)
        badge = QLabel("1º navegador → abas")
        badge.setStyleSheet(_BADGE_STYLE)
        layout.addWidget(badge, 0)
        remove = QPushButton("Remover")
        remove.setCursor(Qt.PointingHandCursor)
        remove.clicked.connect(lambda *_: self._remove_row("apps", row))
        layout.addWidget(remove, 0)
        self._app_rows.append((row, combo, badge))
        self._refresh_counters()
        self._on_changed()
        return combo

    def _add_tab_row(self, value: str = "") -> QLineEdit | None:
        """Adiciona uma linha de Aba/Site (respeitando ``MAX_ROUTINE_TABS``)."""
        if len(self._tab_rows) >= MAX_ROUTINE_TABS:
            self._refresh_counters()
            return None
        row, layout = self._new_row(self._tabs_rows_layout)
        edit = QLineEdit()
        edit.setText(str(value or ""))
        edit.setPlaceholderText("URL completa (https://...) ou nome do site (netflix)")
        edit.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        edit.textChanged.connect(lambda *_: self._on_changed())
        layout.addWidget(edit, 1)
        remove = QPushButton("Remover")
        remove.setCursor(Qt.PointingHandCursor)
        remove.clicked.connect(lambda *_: self._remove_row("tabs", row))
        layout.addWidget(remove, 0)
        self._tab_rows.append((row, edit))
        self._refresh_counters()
        self._on_changed()
        return edit

    def _remove_row(self, kind: str, row: QWidget) -> None:
        """Remove a linha do layout (widget ``setParent(None)``) e atualiza contadores."""
        rows = self._app_rows if kind == "apps" else self._tab_rows
        for index, entry in enumerate(list(rows)):
            if entry[0] is row:
                rows.pop(index)
                break
        row.setParent(None)
        row.deleteLater()
        self._refresh_counters()
        self._on_changed()

    def _refresh_counters(self) -> None:
        """Atualiza contadores ``n/8`` e ``n/6`` e desabilita ``+`` no limite."""
        app_count = len(self._app_rows)
        tab_count = len(self._tab_rows)
        self.lbl_app_counter.setText(f"{app_count}/{MAX_ROUTINE_APPS}")
        self.lbl_tab_counter.setText(f"{tab_count}/{MAX_ROUTINE_TABS}")
        self.btn_add_app.setEnabled(app_count < MAX_ROUTINE_APPS)
        self.btn_add_tab.setEnabled(tab_count < MAX_ROUTINE_TABS)
        # Selo "1º navegador → abas" somente na PRIMEIRA linha de navegador.
        first_browser_marked = False
        for _row, combo, badge in self._app_rows:
            is_browser = is_browser_app(combo.currentText())
            show = is_browser and not first_browser_marked
            if show:
                first_browser_marked = True
            badge.setVisible(show)

    # ------------------------------------------------------------------ #
    # Validação e resultado
    # ------------------------------------------------------------------ #
    def _on_changed(self, *_args) -> None:
        self._refresh_counters()
        self._validate()

    def app_values(self) -> list[str]:
        """Apps digitados/selecionados, na ordem das linhas (sem vazios)."""
        return [
            combo.currentText().strip()
            for _row, combo, _badge in self._app_rows
            if combo.currentText().strip()
        ]

    def tab_values(self) -> list[str]:
        """Abas/sites digitados, na ordem das linhas (sem vazios)."""
        return [edit.text().strip() for _row, edit in self._tab_rows if edit.text().strip()]

    def routine_name(self) -> str:
        return self.edt_name.text().strip()

    def routine_data(self) -> dict:
        """Payload do schema v2 salvo no ``config["routines"]``."""
        return {"apps": self.app_values(), "tabs": self.tab_values()}

    def validation_error(self) -> str:
        """Mensagem de erro inline (``""`` quando o formulário está válido)."""
        name = self.routine_name()
        if not name:
            return "Informe um nome para a rotina."
        normalized = normalize_routine_name(name)
        if not normalized:
            return "O nome da rotina precisa ter letras ou números."
        for existing in self._existing_names:
            if existing == self._original_name:
                continue
            if normalize_routine_name(existing) == normalized:
                return f'Já existe uma rotina chamada "{existing}".'
        apps = self.app_values()
        tabs = self.tab_values()
        if len(apps) > MAX_ROUTINE_APPS:
            return f"Máximo de {MAX_ROUTINE_APPS} apps por rotina."
        if len(tabs) > MAX_ROUTINE_TABS:
            return f"Máximo de {MAX_ROUTINE_TABS} abas por rotina."
        if not apps and not tabs:
            return "Adicione pelo menos 1 app ou 1 aba."
        return ""

    def _validate(self) -> bool:
        """Atualiza a mensagem inline e habilita/desabilita Salvar."""
        error = self.validation_error()
        self.lbl_error.setText(error)
        self.btn_save.setEnabled(not error)
        return not error

    def accept(self) -> None:  # noqa: D102 (API Qt)
        if not self._validate():
            return
        super().accept()



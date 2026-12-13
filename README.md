<p align="center"><img src="assets/backseat-icon.png" width="128" alt="BackSeat AI"></p>

<h1 align="center">BackSeat AI</h1>

<p align="center">
Assistente pessoal de desktop por voz, <strong>offline-first</strong> e em <strong>PT-BR</strong>:
escuta uma <em>wake word</em>, transcreve o comando, entende a intenção e responde em voz neural —
controlando o sistema, abrindo aplicativos e tocando músicas no Spotify.
</p>

<p align="center">
  <img alt="Python" src="https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white">
  <img alt="PySide6" src="https://img.shields.io/badge/GUI-PySide6%20(Qt6)-41CD52?logo=qt&logoColor=white">
  <img alt="Linux" src="https://img.shields.io/badge/Linux-Mint%20%2F%20Ubuntu-FCC624?logo=linux&logoColor=black">
  <img alt="Windows" src="https://img.shields.io/badge/Windows-10%20%2F%2011-0078D6?logo=windows&logoColor=white">
</p>

---

## ✨ Funcionalidades

- **Ativação por Wake Word offline** com [`openWakeWord`](https://github.com/dscripka/openWakeWord)
  (modelos ONNX prontos como `hey_jarvis`, `alexa`, `hey_mycroft` ou `.onnx` personalizado) e
  detecção de fala com **Silero VAD** (`silero-vad-lite`), com fallback adaptativo por RMS.
- **Transcrição (STT) com roteamento inteligente**: **Groq Whisper** e **Deepgram Nova-3 Multi**
  (com fallback automático entre provedores) e, como último recurso, **Gemini Áudio Direto**
  (áudio multimodal enviado direto ao modelo).
- **Inteligência via Gemini API** com *Function Calling* manual, além de um
  **FastRouter** local que resolve comandos inequívocos (hora/data, cálculo, abrir site,
  travar tela, mídia, print, abrir apps) sem chamar a nuvem. Entre as **skills locais**:
  notas rápidas, timers/cronômetro/Pomodoro, controle de sistema (energia, volume, microfone),
  captura de tela, área de transferência, recursos do sistema, busca na web e **integração Spotify**.
- **Voz neural em PT-BR** com [`edge-tts`](https://github.com/rany2/edge-tts), com perfis de voz
  selecionáveis (Feminina, Masculina, estilo J.A.R.V.I.S. e estilo Visão) e voz em inglês opcional.
- **Atalho global configurável** por captura de tecla (ex.: `Ctrl + Espaço`), **modo de conversa
  contínua** (*follow-up*), **modo silencioso** (*stealth*) e **ícone na bandeja** (*System Tray*).
- **Botão "Limpar todas as chaves"** nas Configurações, com limpeza imediata em disco e em memória
  (Gemini, Groq, Deepgram e credenciais do Spotify).

### Como uma interação flui

```
Microfone → Wake Word (openWakeWord) → Silero VAD → Whisper/Groq | Deepgram/Direct  →  FastRouter (local)  →  Gemini (Function Calling)  →  edge-tts (voz)  →  Ilha / Bandeja
```

---

## 🧰 Requisitos

### Software

- **Python 3.10+** (recomendado)
- **Linux (Linux Mint / Ubuntu)** ou **Windows 10 / 11**

#### Dependências de sistema — Linux (Mint / Ubuntu)

```bash
sudo apt update
sudo apt install -y python3-venv python3-pip \
  portaudio19-dev \
  python3-xlib \
  xclip xdg-utils pulseaudio-utils \
  libxcb-cursor0 libxkbcommon-x11-0
```

- `portaudio19-dev` → backend de áudio do `sounddevice`.
- `python3-xlib` → backend X11 do `pynput` (atalho global).
- `xclip` / `xdg-utils` / `pulseaudio-utils` → área de transferência, abrir URLs e volume (`pactl`).
- `libxcb-cursor0`, `libxkbcommon-x11-0` → bibliotecas que o Qt (PySide6) precisa no X11.

> Em algumas distribuições pode ser necessário instalar bibliotecas xcb adicionais exigidas pelo Qt.

#### Dependências de sistema — Windows

Nenhum pacote de sistema extra é necessário: as bibliotecas de áudio e automação
(`pycaw`, `comtypes`, `sounddevice`) já resolvem seus binários via `pip`.

### Chaves de API

| Provedor | Obrigatória | Para que serve | Onde obter |
|---|---|---|---|
| **Gemini** | ✅ Sim | Inteligência principal, *Function Calling* e (opcional) áudio direto | https://aistudio.google.com/app/apikey |
| **Groq** | ➖ Opcional | Transcrição rápida via Whisper | https://console.groq.com/keys |
| **Deepgram** | ➖ Opcional | Transcrição multilíngue Nova-3 Multi | https://console.deepgram.com/ |

> Sem **Groq**/**Deepgram**, a transcrição cai para o **Gemini Áudio Direto** (também é preciso ter a chave do Gemini).
> Sem nenhuma chave de transcrição configurada, apenas a chave do **Gemini** é obrigatória para o assistente funcionar.

---

## 🚀 Instalação e Execução (Modo Desenvolvimento)

```bash
# 1. Clone o repositório
git clone <URL_DO_REPOSITORIO>
cd BackSeatAI

# 2. Crie e ative o ambiente virtual
python3 -m venv .venv

# Linux / macOS
source .venv/bin/activate

# Windows (PowerShell)
# .venv\Scripts\activate

# 3. Instale as dependências
pip install -r requirements.txt

# 4. Execute o assistente
python main.py
```

Ao iniciar, o BackSeat AI exibe a **ilha flutuante** (*sidebar*) e o **ícone na bandeja** do sistema.

---

## ⚙️ Configuração e Isolamento de Dados

Toda a personalização é feita pela interface, **não sendo necessário editar arquivos à mão**:

1. Abra as **Configurações** pelo menu da **bandeja** (*System Tray ▸ Configurações*) ou pelo botão
   de engrenagem na ilha.
2. Na aba **APIs**, cole a **Gemini API Key** (obrigatória) e, se quiser, as chaves **Groq** e **Deepgram**.
   Use também o botão **"Limpar todas as chaves"** para zerar as credenciais do arquivo e da memória.
3. Na aba **Geral**, personalize **nome do assistente**, **ícone** (`.png`, `.ico`, `.svg`, `.jpg`),
   **perfil/voz**, **motor de wake word**, **sensibilidade do microfone/VAD** e o
   **atalho global de escuta manual** (basta clicar em *Alterar* e pressionar a combinação).

### Onde o `config.json` é salvo

O arquivo de configuração **nunca é embutido no executável** — ele fica sempre em um local
gravável e isolado por modo de execução:

| Modo de execução | Caminho do `config.json` |
|---|---|
| **Desenvolvimento** (`python main.py`) | `./config.json` (raiz do projeto) |
| **Executável — Linux** | `~/.config/backseatai/config.json` |
| **Executável — Windows** | `%APPDATA%\BackseatAI\config.json` |

> Essa separação evita vazar chaves de API ao compactar/distribuir a pasta `dist/`.
> O `config.example.json` do repositório é apenas um **modelo** com todas as chaves vazias;
> ele não é lido em tempo de execução.

---

## 📦 Gerando o Executável (PyInstaller)

O pipeline oficial de build usa **PyInstaller** no modo `--onedir` (pasta, inicialização mais rápida
que um único arquivo). Com a `.venv` ativa, instale o PyInstaller e o Pillow (necessário para gerar o `.ico`):

```bash
pip install pyinstaller Pillow
```

Passo a passo:

```bash
# 1. (Opcional) Gera assets/icon.ico multi-resolução (16→256) a partir de assets/backseat-icon.png
python build_icon.py

# 2. Gera o executável em dist/BackseatAI/
python build.py

# 3. (Linux) Cria o atalho no menu de aplicativos do usuário
python build.py --install-desktop
```

- `python build.py` gera a pasta **`dist/BackseatAI/`** com o binário, dependências e recursos
  (`assets/`, `models/` e binários nativos como o `silero_vad_lite`).
- `python build.py --install-desktop` executa o build e cria o arquivo
  `~/.local/share/applications/backseatai.desktop` (atalho no menu, Linux apenas).
- O `config.json` **não** entra no build: em execução ele é lido/gravado no diretório de dados do usuário
  (ver tabela de isolamento acima).

---

## 🗂️ Estrutura do Projeto e Testes

```
BackSeatAI/
├── assets/        # Ícones (backseat-icon.png, icon.ico)
├── audio/         # Captura de áudio, VAD (Silero), Wake Word e STT + TTS
├── brain/         # Integração com o Gemini (Function Calling)
├── core/          # Configuração, atalhos de teclado e adaptação de SO
├── skills/        # Skills locais, roteador rápido, timers, Spotify e normalização de texto
├── ui/            # Ilha (sidebar), bandeja (tray) e diálogo de configurações
├── models/        # Modelos locais (Vosk / openWakeWord)
├── tests/         # Testes unitários
├── main.py        # Ponto de entrada (BackseatController)
├── build.py       # Build PyInstaller (--onedir) + atalho no menu
├── build_icon.py  # Geração do assets/icon.ico
├── config.example.json
└── requirements.txt
```

### Rodando os testes

```bash
python -m unittest discover -s tests
```

---

<p align="center"><sub>BackSeat AI — assistente pessoal por voz para o seu desktop. 🎙️</sub></p>


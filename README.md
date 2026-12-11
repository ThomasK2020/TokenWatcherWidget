# TokenWatcher Cockpit V5.0.0 MULTI-ENGINE

Cockpit de télémétrie temps réel (`1,0 s`) pour stations IA locales AMD (APU Strix Halo UMA / GPU Radeon : Vulkan `llama-server`, Lemonade multimodal, ComfyUI ROCm, ROCm `vLLM` V0/V1 & mode hybride `[DUAL RUN]`, `Ollama`, proxy `OpenCode`, `Open WebUI`) et quotas Cloud multi-profils (`Hermes Agent`).

Le projet associe un démon Python léger (`stdlib` + `PyYAML`, zéro dépendance HTTP/système externe) et une fenêtre native sans bordure **GTK4 / WebKitGTK 6.0** sous Linux GNOME Wayland (avec point d'entrée multi-OS compatible Windows 11 Edge WebView2 via `run_widget.py`).

---

## Installation

### Option A — Déploiement Autonome sur Station IA Existante (Recommandé)

Sur un poste disposant déjà de son environnement IA (Lemonade, vLLM, Ollama, Open WebUI, Hermes, OpenCode), l'installateur autonome modulaire de [`local-ai-workstation-setup`](https://github.com/ThomasK2020/local-ai-workstation-setup) déploie ou met à jour le Cockpit en espace utilisateur sans toucher à Docker, aux moteurs LLM ni aux fichiers `.env` :

```bash
# Exécution directe en une ligne depuis GitHub (0 sudo requis sur Ubuntu GNOME standard)
curl -fsSL https://raw.githubusercontent.com/ThomasK2020/local-ai-workstation-setup/main/scripts/setup-Standalone-AIprojects.sh | bash -s -- --module widget
```

Ou depuis un clone local de `local-ai-workstation-setup` :

```bash
# Audit préalable à blanc (vérifie APT, typelibs WebKit-6.0, systemd --user et ports IA actifs)
bash scripts/setup-Standalone-AIprojects.sh --module widget --dry-run

# Installation / mise à jour dans ~/Projects/TokenWatcherWidget (ou --dir <chemin>)
bash scripts/setup-Standalone-AIprojects.sh --module widget
```

Ce flux extrait automatiquement les typelibs `WebKit-6.0` et `JavaScriptCore-6.0` dans `~/.local/lib/girepository-1.0` si `gir1.2-webkit-6.0` est absent, préserve `config/tokenwatcher.yaml`, exécute un smoke-test headless GTK4/WebKit6, active `tokenwatcher-daemon.service` et valide la génération de `/tmp/tokenwatcher_widget_state.json`.

---

### Option B — Installation Locale Directe depuis ce Dépôt

#### 1. Prérequis système (Ubuntu / GNOME)

```bash
sudo apt-get update && sudo apt-get install -y \
  python3-venv python3-gi python3-yaml \
  gir1.2-gtk-4.0 gir1.2-webkit-6.0 gir1.2-javascriptcoregtk-6.0
```

#### 2. Clonage & configuration des services `systemd --user`

```bash
git clone https://github.com/ThomasK2020/TokenWatcherWidget.git
cd TokenWatcherWidget
chmod +x scripts/*.sh
./scripts/install_local_widget.sh
systemctl --user enable --now tokenwatcher-daemon.service
```

`install_local_widget.sh` crée l'environnement Python hybride `.venv` (`--system-site-packages`), déploie `tokenwatcher-daemon.service` et `tokenwatcher-widget.service` dans `~/.config/systemd/user/` avec les chemins dynamiques du poste, et génère le lanceur GNOME **TokenWatcher Cockpit V5.0.0**.

---

## Lancement

- **Mode Production (défaut — télémétrie réelle, sans barre de simulation)** :
  ```bash
  ./scripts/start_widget.sh
  # ou point d'entrée multi-OS (Linux GTK4/WebKit6 & Windows 11 WebView2) :
  python3 run_widget.py
  ```
- **Mode Préproduction (débloque les pastilles de topologie `1..5` dont `5. Parallèle (Cloud + Local)` et le simulateur énergétique `600×`)** :
  ```bash
  ./scripts/start_widget.sh --preprod
  # ou :
  python3 run_widget.py --preprod
  ```
  *(Également commutable à chaud depuis le pied de page via le contrôle **Simulateur et preprod mode**).*

---

## Architecture & Capacités Clés (V5.0.0 MULTI-ENGINE)

- **Chaînes d'exécution parallèles (`active_chains`), vLLM ROCm V0/V1 (`[DUAL RUN]`) & Multimodal (Lemonade + ComfyUI)** : Détection simultanée des orchestrations hybrides (`Hermes (Cloud) ──► OpenCode (Local)` + sous-agents Cloud), suivi temps réel des moteurs locaux (`Vulkan :8001/:8002`, `Lemonade :13305`, `Proxy :13306`, `ROCm vLLM :8000` V0/V1 avec résolution dynamique du client et mode hybride `DUAL ENGINE`, `ComfyUI :8188`, `OpenWebUI :8080`, `Ollama :11434`), distinction automatique LLM vs moteurs multimodaux (`sd-cpp`, `whispercpp`, `kokoro`, workflows `ComfyUI` image/vidéo/audio) et suivi mémoire unifiée `VRAM + GTT` (`sysfs` + `/proc/<pid>/fdinfo`) avec jauge de plafond GPU physique.
- **Quotas Cloud Multi-Profils & Jauges 10 Carrés** : Agrégation SQLite multi-profils Hermes (`include_all_profiles: true`), fenêtres glissantes `TokPerMin (60s)`, `RPM`, `RPD`, compteurs cumulés `1H | 4H | 1D`, jauges segmentées 10 carrés (`Jauge de l'Usage des Tokens`) et modale d'aide interactive.
- **Flux Énergétique & Rendement Silicium (`#ep-section`)** : Calcul en direct du rendement net `tok/s ÷ W ➔ tok/J`, auto-calibration de la puissance de repos batterie par profil ACPI (`~/.cache/tokenwatcher/power_baseline.json`), estimation d'autonomie IA et badge `AC Plugged`.
- **Isolation IPC & Internationalisation FR/EN** : État atomique écrit exclusivement sur `/tmp/tokenwatcher_widget_state.json` (aucune interférence avec l'extension GNOME TopBar `/tmp/tokenwatcher_state.json`) et dictionnaire bilingue externalisé dans `config/i18n_labels.json`.

---

## Configuration

Éditez `config/tokenwatcher.yaml` pour adapter les ports des services (`proxy`, `vulkan`, `vllm_rocm`, `open_webui`, `lemonade_admin`, `ollama`, `comfyui`), la calibration repos batterie (`power.idle_baseline_watts`), l'efficacité énergétique (`efficiency`), le fichier IPC (`/tmp/tokenwatcher_widget_state.json`), le routage Cloud/Local (`inference_routing`) ou les plafonds Cloud (`cloud_quotas`), puis redémarrez le démon :

```bash
systemctl --user restart tokenwatcher-daemon.service
```

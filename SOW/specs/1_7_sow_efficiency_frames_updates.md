# 1-7 SOW : Efficiency Frames Updates (Flux Énergétique & Rendement Silicium)

**Statut :** `IMPLEMENTED (V4.2.9+)`  
**Cible :** `~/data/AI-workspace/TokenWatcherWidget/Widget/` (`config/tokenwatcher.yaml`, `src/tokenwatcher_daemon.py`, `config/i18n_labels.json`, `ui/index.html`)

---

## 1. Objectif & Architecture de l'Évolution

Enrichir en place la section **`#ep-section`** (*Flux Énergétique & Rendement Silicium*, placée juste au-dessus du Footer `#main-footer`) avec l'architecture SVG vectorielle connectée en **3 cadres (`1 ÷ 2 = 3`)**, strictement conforme aux règles de police `>= 10px`, Zéro-Hardcode et i18n plat symétrique FR/EN :

1. **Cadre 1 (Gauche) — `1. DÉBIT EN TOKENS (LOCAL)`** :
   - Affiche le moteur local actif et son port dynamique résolu depuis l'IPC (`⚙ Lemonade Vulkan :<port>`, `vLLM ROCm :<port>`, `Ollama :<port>`).
   - **Périmètre Local exclusif** : en mode `prod`, si seul le Cloud-Tier est actif (`cloudOnly`), ferme le robinet et affiche explicitement `☁️ Cloud-Tier seul · Non applicable` / `N/A (Cloud)` / `Calculé uniquement en Local (APU)`.
   - Vasque réceptrice plane épurée (sans vague).
2. **Cadre 2 (Centre) — `2. PUISSANCE & BATTERIE / AC`** :
   - Puissance instantanée (`W` = `Joules/seconde`) + barre de charge thermique.
   - **Éclair central statique** dont l'épaisseur (`stroke-width`) et la teinte (`#10B981` <= 15 W, `#F59E0B` nominal, `#EF4444` >= 55 W) varient proportionnellement aux Watts tirés.
   - **Pile verticale graduée compacte à gauche** (`74%` ou `⚡74%` sur secteur) + `Wh`, `Joules` et `AC Plugged` alignés à droite.
3. **Cadre 3 (Droite) — `3. BILAN : RENDEMENT & AUTONOMIE` (3 sous-cadres empilés)** :
   - **Sous-cadre 1 (`RENDEMENT`)** : Verdict dynamique, score `tok/J` et **échelle visuelle graduée à 4 paliers (`0 · 0,6 · 1,2 · 2,0 · 3+` : Faible / Modérée / Bonne / Top)** avec curseur mobile `#ep-eff-pointer`.
   - **Sous-cadre 2 (`AUTONOMIE IA ESTIMÉE`)** : Format **`1h 21m`** sur batterie ou **`AC Plugged (∞)`** sur secteur (tandis que le badge d'en-tête `#ep-ai-time-badge` conserve le format compact `xxx min` / `∞`).
   - **Sous-cadre 3 (`INFOS`, aligné à gauche)** :
     - Équation en direct : `58,4 ÷ 38,0 = 1,54 tok/J`
     - Coût requête en `€` & `J/t` : `Req (0,054M) : 0,002 € · 0,65 J/t`
     - Profil capacité LLM : `Profil : ~30B MoE (3B actifs)`
     - Référence tarifaire : `Tarif: 0,045 €/Mtok (0,25 €/kWh)`

---

## 2. Mode `prod` vs `--preprod` & Contrat IPC (`/tmp/tokenwatcher_widget_state.json`)

| Mode d'exécution | Commande / Action | Affichage UI (`#ep-section`) | Source des données |
| --- | --- | --- | --- |
| **Production (défaut)** | `python3 Widget/run_widget.py` (`?mode=prod`) | Uniquement le schéma SVG 3 cadres (sans sliders ni boutons de simulation). | Lecture live 1 Hz de `/tmp/tokenwatcher_widget_state.json` (`applyIpcPayload` -> `epSyncFromIpc`). |
| **Préproduction / Simulateur** | `python3 Widget/run_widget.py --preprod` **ou** bouton Footer `"Simulateur et preprod mode"` | Débloque `Simuler Décharge (600×)`, `Reset / Live` et les 3 panneaux de sliders (`Débit + Requête Mtok`, `Conso Watts`, `Source Batterie / AC`). | Sliders interactifs (`manualOverride`) + bouton `Reset / Live` pour resynchroniser sur l'IPC réel. |

### 2.1 Configuration Zéro-Hardcode (`Widget/config/tokenwatcher.yaml`)

```yaml
efficiency:
  electricity_eur_per_kwh: 0.25
  discrete_ref_tok_per_j: 0.28
```

Le démon `src/tokenwatcher_daemon.py` injecte `electricity_eur_per_kwh` dans `hardware_amd`, les ports réels dans `service_ports` / `inference_engines`, et la capacité batterie exacte `battery_full_wh` depuis `/sys/class/power_supply/BAT*`.

### 2.2 Contrat d'Hydratation (`epSyncFromIpc` / `window.updateEnergyPowerFromTelemetry`)

Outre le schéma complet du démon (`/tmp/tokenwatcher_widget_state.json`), `window.updateEnergyPowerFromTelemetry(payload)` (alias de `epSyncFromIpc`) accepte directement des surcharges unitaires (`tg_tps`, `power_w`, `energy_wh`, `ac_online`, `request_tokens`, `local_engine`, `cloud_only`).

---

## 3. Clés Plates i18n (`Widget/config/i18n_labels.json` & `DEFAULT_I18N`)

Conformément à l'architecture plate V4.2.9+ (`children.length === 0` sur tout `[data-i18n]` et zéro ternaire JS codé en dur), l'intégralité des libellés est externalisée sous le préfixe plat `ep.*` (`ep.title`, `ep.svg.col1_title`, `ep.svg.engine_cloud_only`, `ep.svg.speed_na_cloud`, `ep.svg.scope_local`, `ep.svg.scope_cloud`, `ep.svg.eff_hdr`, `ep.svg.scale_low..top`, `ep.svg.autonomy_hdr`, `ep.svg.autonomy_ac`, `ep.svg.infos_hdr`, `ep.svg.jpt_live_fmt`, `ep.svg.cap_*`, `ep.svg.tarif_live_fmt`, `ep.ctrl.req_lbl`, etc.).

---

## 4. Checklist de Validation V4.2.9+

- `[x]` `python3 Widget/run_widget.py` (mode `prod`) affiche uniquement les 3 cadres connectés (`1 ÷ 2 = 3`), sans sliders, alimentés à 1 Hz par `/tmp/tokenwatcher_widget_state.json`.
- `[x]` `python3 Widget/run_widget.py --preprod` et le bouton Footer `"Simulateur et preprod mode"` débloquent les 3 leviers interactifs (`Débit + Requête Mtok`, `Puissance + Presets`, `Source Batterie / Secteur AC`) et le bouton `Simuler Décharge (600×)`.
- `[x]` Lorsque `cloud_only: true` en mode `prod`, le Cadre 1 ferme le robinet et affiche `N/A (Cloud)` + `AUCUN LLM LOCAL ACTIF` (`NO ACTIVE LOCAL LLM`).
- `[x]` Lorsque le chargeur est branché (`ac_online: true`), la pile verticale compacte du Cadre 2 et le texte `AC Plugged (∞)` du Cadre 3 s'affichent en **Blanc Crème (`#FAF6EE` / `#EDE4D3`)** (et `Xh YYm` ex. `1h 21m` sur batterie).
- `[x]` Toutes les polices CSS et SVG respectent strictement `font-size >= 10px` et basculent instantanément `FR <-> EN`.

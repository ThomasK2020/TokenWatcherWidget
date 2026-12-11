#!/usr/bin/env python3
"""
Démon Principal TokenWatcher V5.0.1.
Orchestre les 3 sondes (AmdSysfsProbe, EnginesHttpProbe, SqliteTelemetryReader)
à un intervalle de 1.0s et écrit atomiquement l'état dans /tmp/tokenwatcher_widget_state.json.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

from probes.amd_sysfs import AmdSysfsProbe
from probes.engines_http import EnginesHttpProbe
from probes.sqlite_readers import SqliteTelemetryReader

DEFAULT_PORTS_CONFIG: Dict[str, Any] = {
    "services": {
        "proxy": {"host": "127.0.0.1", "port": 13306, "unit": "lemonade-opencode-proxy.service"},
        "vulkan": {"host": "127.0.0.1", "port": 8001, "slots_endpoint": "/slots", "metrics_endpoint": "/metrics"},
        "lemonade_admin": {
            "host": "127.0.0.1",
            "port": 13305,
            "health_endpoint": "/api/v1/health",
            "models_endpoint": "/api/v1/models",
            "metrics_endpoint": "/metrics",
        },
        "vllm_rocm": {"host": "127.0.0.1", "port": 8000, "metrics_endpoint": "/metrics", "models_endpoint": "/v1/models"},
        "open_webui": {"host": "127.0.0.1", "port": 8080},
        "ollama": {"host": "127.0.0.1", "port": 11434, "ps_endpoint": "/api/ps"},
        "comfyui": {
            "host": "127.0.0.1",
            "port": 8188,
            "metrics_url": "http://127.0.0.1:8188/system_stats",
            "stats_endpoint": "/system_stats",
            "queue_endpoint": "/queue",
            "history_endpoint": "/history?max_items=1",
            "enabled": True,
        },
    },
    "hermes": {
        "active_profile": "auto",
        "include_all_profiles": True,
        "active_session_window_sec": 120,
        "max_sessions": 25,
    },
    "cloud_quotas": {
        "default": {"label": "Cloud API", "tpm_ceiling": 2000000, "rpm_ceiling": 1000, "rpd_ceiling": 10000},
        "models": {},
    },
    "ipc": {
        "state_file": "/tmp/tokenwatcher_widget_state.json",
        "polling_interval_sec": 1.0,
    },
    "efficiency": {
        "electricity_eur_per_kwh": 0.25,
        "discrete_ref_tok_per_j": 0.28,
        "discrete_ref_label": "GPU discret 300W (~0.28 tok/J)",
    },
    "power": {
        "idle_baseline_watts": "auto",
        "fallback_idle_watts": 12.0,
        "idle_max_gpu_busy_pct": 5,
        "idle_max_cpu_busy_pct": 15,
        "idle_min_window_sec": 15,
        "baseline_cache_file": "~/.cache/tokenwatcher/power_baseline.json",
    },
}


class TokenWatcherDaemon:
    def __init__(self, config_dir: Path) -> None:
        self.config_dir = config_dir
        self.sysfs_probe = AmdSysfsProbe()
        self.sqlite_reader = SqliteTelemetryReader()
        self.engines_probe: EnginesHttpProbe | None = None
        self._full_config: Dict[str, Any] = {}
        self._config_file_name: str = "tokenwatcher.yaml"
        self._last_active_efficiency: float = 0.0
        self._last_active_tg_speed: float = 0.0
        self._last_active_watts: float = 0.0
        self._last_active_model: str = ""
        self._eff_ema: Optional[float] = None
        self._peak_efficiency: float = 0.0
        self._history_efficiency: List[float] = []
        self._multimodal_meter: Dict[str, Dict[str, Any]] = {}
        self._last_vk_active_ts: float = 0.0
        self._last_vllm_active_ts: float = 0.0

    def load_ports_config(self) -> Dict[str, Any]:
        """Charger config/tokenwatcher.yaml (avec repli rétrocompatible sur config/ports.yaml)."""
        merged = {
            "services": {k: dict(v) for k, v in DEFAULT_PORTS_CONFIG["services"].items()},
            "hermes": dict(DEFAULT_PORTS_CONFIG["hermes"]),
            "cloud_quotas": {
                "default": dict(DEFAULT_PORTS_CONFIG["cloud_quotas"]["default"]),
                "models": dict(DEFAULT_PORTS_CONFIG["cloud_quotas"]["models"]),
            },
            "ipc": dict(DEFAULT_PORTS_CONFIG["ipc"]),
            "efficiency": dict(DEFAULT_PORTS_CONFIG["efficiency"]),
            "power": dict(DEFAULT_PORTS_CONFIG["power"]),
        }
        primary_file = self.config_dir / "tokenwatcher.yaml"
        legacy_file = self.config_dir / "ports.yaml"
        cfg_file = primary_file if primary_file.is_file() else (legacy_file if legacy_file.is_file() else primary_file)
        self._config_file_name = cfg_file.name
        if cfg_file.is_file():
            try:
                loaded = yaml.safe_load(cfg_file.read_text(encoding="utf-8")) or {}
                if isinstance(loaded.get("services"), dict):
                    for k, v in loaded["services"].items():
                        if isinstance(v, dict):
                            merged["services"].setdefault(k, {}).update(v)
                if isinstance(loaded.get("hermes"), dict):
                    merged["hermes"].update(loaded["hermes"])
                if isinstance(loaded.get("cloud_quotas"), dict):
                    cq = loaded["cloud_quotas"]
                    if isinstance(cq.get("default"), dict):
                        merged["cloud_quotas"]["default"].update(cq["default"])
                    if isinstance(cq.get("models"), dict):
                        merged["cloud_quotas"]["models"].update(cq["models"])
                if isinstance(loaded.get("ipc"), dict):
                    merged["ipc"].update(loaded["ipc"])
                if isinstance(loaded.get("efficiency"), dict):
                    merged["efficiency"].update(loaded["efficiency"])
                if isinstance(loaded.get("power"), dict):
                    merged["power"].update(loaded["power"])
                if isinstance(loaded.get("inference_routing"), dict):
                    merged["inference_routing"] = dict(loaded["inference_routing"])
            except Exception as exc:
                print(f"Avertissement lecture {cfg_file.name}: {exc}")

        self._full_config = merged
        self.sysfs_probe.configure_power(merged.get("power"))
        self.sqlite_reader.configure(
            hermes_cfg=merged["hermes"],
            quotas_cfg=merged["cloud_quotas"],
            routing_cfg=merged.get("inference_routing"),
        )
        self.engines_probe = EnginesHttpProbe(merged)
        return merged

    async def collect_once(self) -> Dict[str, Any]:
        """Fusionner les données des 3 sondes dans le schéma JSON V5.0.1."""
        if not self._full_config or self.engines_probe is None:
            self.load_ports_config()

        assert self.engines_probe is not None

        sysfs_raw, sqlite_data, vulkan_data, vllm_data, ollama_instances, comfy_instances = await asyncio.gather(
            asyncio.to_thread(self.sysfs_probe.read_metrics),
            asyncio.to_thread(self.sqlite_reader.read_active_topology_and_tokens),
            self.engines_probe.poll_vulkan_slots(),
            self.engines_probe.poll_vllm_metrics(),
            self.engines_probe.poll_ollama_models(),
            self.engines_probe.poll_comfyui(),
        )

        meta = sysfs_raw.pop("_meta", {})
        services = self._full_config["services"]
        now_ts = time.time()

        vk_online = bool(vulkan_data.get("online", False))
        vk_is_running = bool(
            vk_online
            and (
                int(vulkan_data.get("slots_active", 0)) > 0
                or "RUN" in str(vulkan_data.get("status_label", ""))
            )
        )
        rc_online = bool(vllm_data.get("online", False))
        rc_running_reqs = int(vllm_data.get("running_reqs", 0)) if rc_online else 0
        rc_is_running = bool(rc_online and rc_running_reqs > 0)

        if vk_is_running:
            self._last_vk_active_ts = now_ts
        if rc_is_running:
            self._last_vllm_active_ts = now_ts

        # Attribution dynamique du client sur vLLM (:8000) : Hermes Agent / OpenCode / OpenWebUI / API Direct
        vllm_client = self._resolve_vllm_client(
            sqlite_data=sqlite_data,
            vllm_data=vllm_data,
            vk_online=vk_online,
            services=services,
        )
        vllm_data["client_name"] = vllm_client["client_name"]
        vllm_data["client_port"] = vllm_client["client_port"]

        # Arbitrage topologie & machine à 3 états de session_hero (vulkan | rocm | hybrid)
        active_topology = int(sqlite_data.get("active_topology", 1))
        if rc_is_running and not vk_is_running:
            active_topology = 3
        elif vk_online and active_topology == 4:
            oc_ts = sqlite_data.get("opencode", {}).get("latest_ts", 0.0)
            hm_ts = sqlite_data.get("hermes", {}).get("latest_ts", 0.0)
            if oc_ts > 0 and hm_ts > 0 and abs(hm_ts - oc_ts) < 900:
                active_topology = 1

        vk_recent_ts = max(self._last_vk_active_ts, float(vllm_client["vk_sql_ts"]))
        rc_recent_ts = max(self._last_vllm_active_ts, float(vllm_client["rc_sql_ts"]))

        if vk_is_running and rc_is_running:
            local_backend = "hybrid"
        elif rc_is_running:
            local_backend = "rocm"
        elif vk_is_running:
            local_backend = "vulkan"
        elif rc_online and not vk_online:
            local_backend = "rocm"
        elif vk_online and not rc_online:
            local_backend = "vulkan"
        elif vk_online and rc_online:
            # Double ONLINE · IDLE : arbitrage par l'activité la plus récente (SQLite + dernier RUN démon)
            local_backend = "rocm" if (rc_recent_ts > vk_recent_ts and rc_recent_ts > 0) else "vulkan"
        else:
            local_backend = "rocm" if (active_topology == 3 and rc_online) else "vulkan"

        is_rocm = local_backend == "rocm"
        is_hybrid = local_backend == "hybrid"
        if is_hybrid:
            tg_speed = round(
                float(vulkan_data.get("speed_tps", 0.0)) + float(vllm_data.get("speed_tps", 0.0)),
                1,
            )
            pp_speed = max(
                int(vulkan_data.get("speed_pp_tps", 0)),
                int(vllm_data.get("speed_pp_tps", 0)),
            )
            ttft_candidates = [
                x for x in (float(vulkan_data.get("ttft_sec", 0.0)), float(vllm_data.get("avg_ttft_sec", 0.0))) if x > 0
            ]
            ttft_sec = round(min(ttft_candidates), 2) if ttft_candidates else 0.0
        elif is_rocm:
            tg_speed = float(vllm_data.get("speed_tps", 0.0))
            pp_speed = int(vllm_data.get("speed_pp_tps", 0))
            ttft_sec = float(vllm_data.get("avg_ttft_sec", 0.0))
        else:
            tg_speed = float(vulkan_data.get("speed_tps", 0.0))
            pp_speed = int(vulkan_data.get("speed_pp_tps", 0))
            ttft_sec = float(vulkan_data.get("ttft_sec", 0.0))

        # Efficacité énergétique réelle tok/J (latch en fenêtre active pour éviter le biais IDLE)
        gfx_w = float(sysfs_raw.get("gfx_power_w", 0.0))
        eff_cfg = self._full_config.get("efficiency") or DEFAULT_PORTS_CONFIG["efficiency"]
        eur_per_kwh = float(eff_cfg.get("electricity_eur_per_kwh", 0.20))
        discrete_ref = float(eff_cfg.get("discrete_ref_tok_per_j", 0.28))

        is_generating = bool(vk_is_running or rc_is_running)
        any_local_generating = bool(
            is_generating
            or any(bool(x.get("is_busy")) for x in (vulkan_data.get("extra_lemonade") or []))
            or any(bool(x.get("is_busy")) for x in (ollama_instances or []))
            or any(bool(x.get("is_busy")) for x in (comfy_instances or []))
        )
        self.sysfs_probe.finalize_power_baseline(sysfs_raw, engines_active=any_local_generating)
        if is_hybrid:
            eff_model_hint = f"{vulkan_data.get('model') or 'Llama'} + {vllm_data.get('model') or 'vLLM'}"
        else:
            eff_model_hint = str(
                (vllm_data.get("model") if is_rocm else vulkan_data.get("model")) or ""
            )

        if is_generating and gfx_w > 0 and tg_speed > 0:
            inst_eff = tg_speed / gfx_w
            self._eff_ema = inst_eff if self._eff_ema is None else (0.45 * inst_eff + 0.55 * self._eff_ema)
            eff_val = round(self._eff_ema, 2)
            self._last_active_efficiency = eff_val
            self._last_active_tg_speed = round(tg_speed, 1)
            self._last_active_watts = round(gfx_w, 1)
            self._last_active_model = eff_model_hint
            eff_source = "live"
            eff_tg = self._last_active_tg_speed
            eff_watts = self._last_active_watts
            eff_model = self._last_active_model
            self._history_efficiency.append(eff_val)
            self._history_efficiency = self._history_efficiency[-16:]
        elif self._last_active_efficiency > 0:
            eff_val = self._last_active_efficiency
            eff_source = "last_run"
            eff_tg = self._last_active_tg_speed
            eff_watts = self._last_active_watts
            eff_model = self._last_active_model
        elif gfx_w > 0 and tg_speed > 0:
            eff_val = round(tg_speed / gfx_w, 2)
            eff_source = "session_avg"
            eff_tg = round(tg_speed, 1)
            eff_watts = round(gfx_w, 1)
            eff_model = eff_model_hint
            if not self._history_efficiency:
                self._history_efficiency.append(eff_val)
        else:
            eff_val = 0.0
            eff_source = "idle"
            eff_tg = 0.0
            eff_watts = round(gfx_w, 1)
            eff_model = eff_model_hint

        if eff_val > 0:
            self._peak_efficiency = max(self._peak_efficiency, eff_val)

        if eff_val >= 1.50:
            eff_tier = "ULTRA"
        elif eff_val >= 0.80:
            eff_tier = "GOLD"
        elif eff_val >= 0.35:
            eff_tier = "EFFICIENT"
        elif eff_val > 0:
            eff_tier = "BASELINE"
        else:
            eff_tier = "IDLE"

        joules_per_tok = round(1.0 / eff_val, 2) if eff_val > 0 else 0.0
        kwh_per_1m = round((1_000_000.0 / eff_val) / 3_600_000.0, 3) if eff_val > 0 else 0.0
        eur_per_1m = round(kwh_per_1m * eur_per_kwh, 3) if eff_val > 0 else 0.0
        vs_discrete = round(eff_val / discrete_ref, 1) if (eff_val > 0 and discrete_ref > 0) else 0.0

        sysfs_raw["efficiency_tok_per_j"] = eff_val
        sysfs_raw["efficiency_source"] = eff_source
        sysfs_raw["efficiency_tier"] = eff_tier
        sysfs_raw["efficiency_tg_tps"] = eff_tg
        sysfs_raw["efficiency_watts"] = eff_watts
        sysfs_raw["efficiency_model"] = eff_model
        sysfs_raw["efficiency_peak_tok_per_j"] = round(self._peak_efficiency, 2)
        sysfs_raw["joules_per_token"] = joules_per_tok
        sysfs_raw["kwh_per_1m_tokens"] = kwh_per_1m
        sysfs_raw["eur_per_1m_tokens"] = eur_per_1m
        sysfs_raw["electricity_eur_per_kwh"] = round(eur_per_kwh, 2)
        sysfs_raw["discrete_ref_tok_per_j"] = round(discrete_ref, 2)
        sysfs_raw["vs_discrete_ratio"] = vs_discrete
        sysfs_raw["history_efficiency"] = list(self._history_efficiency)

        # Répartition mémoire APU unifiée (total réel RAM + VRAM carve-out)
        vram_used = float(sysfs_raw.get("vram_used_gb", 0.0))
        vram_total = float(sysfs_raw.get("vram_total_gb", 0.0))
        gtt_used = float(sysfs_raw.get("gtt_used_gb", 0.0))
        mem_total_ram = float(meta.get("mem_total_gb", 0.0))
        mem_avail_ram = float(meta.get("mem_available_gb", 0.0))

        apu_total_gb = round(vram_total + mem_total_ram, 1) or 64.0
        vllm_rocm_gb = float(vllm_data.get("gtt_pool_gb", 0.0)) if vllm_data.get("online") else 0.0

        extra_instances = (
            list(vulkan_data.get("extra_lemonade") or [])
            + list(ollama_instances or [])
            + list(comfy_instances or [])
        )

        def _is_rocm_extra(inst_item: Dict[str, Any]) -> bool:
            fam = str(inst_item.get("backend_family") or "").strip().lower()
            rec = str(inst_item.get("recipe") or "").strip().lower()
            dev = str(inst_item.get("device") or "").strip().lower()
            eng = str(inst_item.get("engine") or "").strip().upper()
            return (
                fam in ("rocm", "hip")
                or rec in ("rocm", "hip")
                or "rocm" in dev
                or (eng == "COMFYUI" and fam != "cpu")
            )

        # Allocations déjà mesurées via fdinfo / ollama_ps (hors estimations catalogue) à soustraire du pool sysfs
        known_extra_rocm_gb = sum(
            float(x.get("uma_alloc_gb") or 0.0)
            for x in extra_instances
            if x.get("online", True) and x.get("uma_source") != "catalog_est" and _is_rocm_extra(x)
        )
        known_extra_other_gb = sum(
            float(x.get("uma_alloc_gb") or 0.0)
            for x in extra_instances
            if x.get("online", True) and x.get("uma_source") != "catalog_est" and not _is_rocm_extra(x)
        )
        known_primary_gb = float(vulkan_data["uma_alloc_gb"]) if vulkan_data.get("uma_alloc_gb") is not None else 0.0
        sysfs_gpu_pool_gb = max(
            0.0,
            (vram_used + gtt_used) - vllm_rocm_gb - known_extra_rocm_gb - known_extra_other_gb,
        )
        lem_est_extras = [
            x for x in extra_instances
            if x.get("online", True)
            and x.get("engine") == "LEMONADE"
            and x.get("uma_source") == "catalog_est"
            and float(x.get("est_size_gb") or 0.0) > 0.0
        ]

        if vulkan_data.get("uma_alloc_gb") is not None:
            vulkan_card_gb = known_primary_gb
            rem_est_pool = max(0.0, sysfs_gpu_pool_gb - vulkan_card_gb)
            if lem_est_extras and rem_est_pool > 0.0:
                tot_w = sum(float(x.get("est_size_gb") or 0.0) for x in lem_est_extras) or 1.0
                for ex in lem_est_extras:
                    ex["uma_alloc_gb"] = round(rem_est_pool * (float(ex.get("est_size_gb") or 0.0) / tot_w), 1)
                    ex["uma_estimated"] = True
        elif vulkan_data.get("online") and lem_est_extras and sysfs_gpu_pool_gb > 0.0:
            prim_w = float(vulkan_data.get("primary_est_size_gb") or 0.0) or 1.0
            tot_w = prim_w + sum(float(x.get("est_size_gb") or 0.0) for x in lem_est_extras)
            vulkan_card_gb = round(sysfs_gpu_pool_gb * (prim_w / tot_w), 1)
            for ex in lem_est_extras:
                ex["uma_alloc_gb"] = round(sysfs_gpu_pool_gb * (float(ex.get("est_size_gb") or 0.0) / tot_w), 1)
                ex["uma_estimated"] = True
        elif not vulkan_data.get("online") and lem_est_extras and sysfs_gpu_pool_gb > 0.0:
            vulkan_card_gb = 0.0
            tot_w = sum(float(x.get("est_size_gb") or 0.0) for x in lem_est_extras)
            for ex in lem_est_extras:
                ex["uma_alloc_gb"] = round(sysfs_gpu_pool_gb * (float(ex.get("est_size_gb") or 0.0) / tot_w), 1)
                ex["uma_estimated"] = True
        elif vulkan_data.get("online"):
            vulkan_card_gb = round(sysfs_gpu_pool_gb, 1)
        else:
            vulkan_card_gb = 0.0

        primary_is_rocm = str(vulkan_data.get("llamacpp_backend") or "vulkan").lower() == "rocm"
        llamacpp_rocm_gb = vulkan_card_gb if primary_is_rocm else 0.0
        primary_vulkan_only_gb = 0.0 if primary_is_rocm else vulkan_card_gb

        extra_rocm_gb = round(
            sum(float(x.get("uma_alloc_gb") or 0.0) for x in extra_instances if x.get("online", True) and _is_rocm_extra(x)),
            1,
        )
        extra_other_gb = round(
            sum(float(x.get("uma_alloc_gb") or 0.0) for x in extra_instances if x.get("online", True) and not _is_rocm_extra(x)),
            1,
        )
        # Dissociation stricte Donut UMA (tous moteurs Vulkan vs tous moteurs ROCm, zéro double comptage)
        donut_vulkan_gb = round(primary_vulkan_only_gb + extra_other_gb, 1)
        donut_rocm_gb = round(vllm_rocm_gb + llamacpp_rocm_gb + extra_rocm_gb, 1)

        mm_active_w = (
            gfx_w
            if gfx_w > 0
            else max(
                0.0,
                float(sysfs_raw.get("net_ai_power_w") or sysfs_raw.get("apu_power_w") or 0.0),
            )
        )
        multimodal_apis = self._update_multimodal_metering(
            extra_instances=extra_instances,
            active_w=mm_active_w,
            eur_per_kwh=eur_per_kwh,
        )
        os_used_ram = max(0.0, mem_total_ram - mem_avail_ram)
        total_ai_gb = round(donut_vulkan_gb + donut_rocm_gb, 1)
        # Isoler la part OS pure hors allocation IA déjà comptabilisée en GTT
        os_gb = round(max(0.0, os_used_ram - max(0.0, total_ai_gb - vram_used)), 1)
        free_gb = round(max(0.0, apu_total_gb - total_ai_gb - os_gb), 1)

        def pct_of_apu(val: float) -> float:
            return round((val / apu_total_gb) * 100.0, 1) if apu_total_gb > 0 else 0.0

        vulkan_pct = pct_of_apu(donut_vulkan_gb)
        rocm_pct = pct_of_apu(donut_rocm_gb)
        vllm_card_pct = pct_of_apu(vllm_rocm_gb)
        vulkan_card_pct = pct_of_apu(vulkan_card_gb)
        os_pct = pct_of_apu(os_gb)
        free_pct = pct_of_apu(free_gb)
        total_ai_pct = pct_of_apu(total_ai_gb)

        # Répartition physique VRAM + GTT par carte moteur principale (#card-vulkan & #card-rocm)
        vulkan_tot_r = round(vulkan_card_gb, 1)
        rocm_tot_r = round(vllm_rocm_gb, 1)
        extra_tot_r = round(extra_rocm_gb + extra_other_gb, 1)

        if vulkan_tot_r <= 0.0 or not vulkan_data.get("online"):
            vk_vram_gb, vk_gtt_gb = 0.0, 0.0
        elif vulkan_data.get("vram_gb") is not None and vulkan_data.get("gtt_gb") is not None:
            vk_vram_gb = min(vulkan_tot_r, round(float(vulkan_data["vram_gb"]), 1))
            vk_gtt_gb = round(max(0.0, vulkan_tot_r - vk_vram_gb), 1)
        elif rocm_tot_r <= 0.0 and extra_tot_r <= 0.0:
            vk_vram_gb = min(vulkan_tot_r, round(vram_used, 1))
            vk_gtt_gb = round(max(0.0, vulkan_tot_r - vk_vram_gb), 1)
        else:
            share = vulkan_tot_r / max(0.1, vulkan_tot_r + rocm_tot_r + extra_tot_r)
            vk_vram_gb = min(vulkan_tot_r, round(vram_used * share, 1))
            vk_gtt_gb = round(max(0.0, vulkan_tot_r - vk_vram_gb), 1)

        if rocm_tot_r <= 0.0 or not vllm_data.get("online"):
            rc_vram_gb, rc_gtt_gb = 0.0, 0.0
        elif vllm_data.get("vram_gb") is not None and vllm_data.get("gtt_gb") is not None:
            rc_vram_gb = min(rocm_tot_r, round(float(vllm_data["vram_gb"]), 1))
            rc_gtt_gb = round(max(0.0, rocm_tot_r - rc_vram_gb), 1)
        elif vulkan_tot_r <= 0.0 and extra_tot_r <= 0.0:
            rc_vram_gb = min(rocm_tot_r, round(vram_used, 1))
            rc_gtt_gb = round(max(0.0, rocm_tot_r - rc_vram_gb), 1)
        else:
            rem_vram = max(0.0, vram_used - vk_vram_gb)
            rc_vram_gb = min(rocm_tot_r, round(rem_vram, 1))
            rc_gtt_gb = round(max(0.0, rocm_tot_r - rc_vram_gb), 1)

        # Injection des empreintes calculées dans les cartes moteurs
        vulkan_card = {
            "online": bool(vulkan_data.get("online", False)),
            "badge": vulkan_data["badge"],
            "llamacpp_backend": vulkan_data.get("llamacpp_backend", "vulkan"),
            "model": vulkan_data["model"],
            "host": vulkan_data["host"],
            "port": vulkan_data["port"],
            "status_label": vulkan_data["status_label"],
            "slots": vulkan_data.get("slots") or [],
            "slots_active": int(vulkan_data.get("slots_active", 0)),
            "slots_total": int(vulkan_data.get("slots_total", 0)),
            "speed_tps": vulkan_data["speed_tps"],
            "uma_alloc_gb": vulkan_tot_r,
            "uma_alloc_pct": vulkan_card_pct,
            "vram_gb": vk_vram_gb,
            "gtt_gb": vk_gtt_gb,
            "kv_alloc_gb": vulkan_data["kv_alloc_gb"],
            "ctx_label": vulkan_data["ctx_label"],
            "kv_used_tokens": vulkan_data["kv_used_tokens"],
            "kv_max_tokens": vulkan_data["kv_max_tokens"],
            "kv_pct": vulkan_data["kv_pct"],
            "flags": vulkan_data["flags"],
            "client_name": vulkan_data["client_name"],
            "proxy_name": vulkan_data["proxy_name"],
            "proxy_port": vulkan_data["proxy_port"],
        }

        ow_reqs = sqlite_data.get("openwebui", {}).get("requests") or []
        rocm_card = {
            "online": bool(vllm_data.get("online", False)),
            "badge": vllm_data["badge"],
            "model": vllm_data["model"],
            "host": vllm_data["host"],
            "port": vllm_data["port"],
            "running_reqs": vllm_data["running_reqs"],
            "waiting_reqs": vllm_data["waiting_reqs"],
            "speed_tps": vllm_data["speed_tps"],
            "speed_pp_tps": int(vllm_data.get("speed_pp_tps", 0)),
            "gtt_pool_gb": rocm_tot_r,
            "gtt_pool_pct": vllm_card_pct,
            "vram_gb": rc_vram_gb,
            "gtt_gb": rc_gtt_gb,
            "gtt_active_gb": vllm_data["gtt_active_gb"],
            "paged_cache_pct": vllm_data["paged_cache_pct"],
            "prefix_cache_hit_pct": vllm_data["prefix_cache_hit_pct"],
            "preemptions": vllm_data["preemptions"],
            "avg_ttft_sec": vllm_data["avg_ttft_sec"],
            "flags": list(dict.fromkeys([*(vllm_data.get("flags") or []), meta.get("gfx_arch", "gfx1151")])),
            "client_name": vllm_data["client_name"],
            "client_port": vllm_data["client_port"],
            "client_key": vllm_client["client_key"],
            "client_session": vllm_client["session"],
            "vllm_requests": vllm_data["vllm_requests"] or (ow_reqs if vllm_data["online"] and vllm_client["client_key"] == "webui" else []),
        }

        # Context DNA & Session Hero : STRICTEMENT verrouillés sur le dernier / actif LLM LOCAL
        # (Ne jamais injecter de modèle/compteurs Cloud Gemini dans le cadre Inférence Locale)
        oc_sess = sqlite_data.get("opencode", {}).get("latest_session") or {}
        hm_sess = sqlite_data.get("hermes", {}).get("latest_session") or {}
        hm_local_sess = sqlite_data.get("hermes", {}).get("latest_local_session") or {}
        local_windows = sqlite_data.get("local_time_windows") or {"SESSION": 0, "1H": 0, "24H": 0, "7J": 0, "TOTAL": 0}
        oc_ts_val = float(oc_sess.get("updated_at") or 0.0)
        hm_loc_ts_val = float(hm_local_sess.get("updated_at") or 0.0)
        vk_local_sess = hm_local_sess if (hm_loc_ts_val > oc_ts_val and hm_local_sess) else oc_sess
        rc_local_sess = vllm_client.get("session") or {}

        if is_hybrid:
            local_port = int(vulkan_card["port"])
            secondary_port = int(rocm_card["port"])
            hero_badge = "[DUAL RUN]"
            local_status = f"DUAL RUN ({max(1, int(vulkan_data.get('slots_active', 1)))} slot + {rc_running_reqs} req)"
            active_title = (
                rc_local_sess.get("title")
                or vk_local_sess.get("title")
                or "Exécution Parallèle Vulkan + ROCm"
            )
            workspace_dir = (
                vk_local_sess.get("directory")
                or vk_local_sess.get("cwd")
                or rc_local_sess.get("directory")
                or rc_local_sess.get("cwd")
                or str(Path(__file__).resolve().parent.parent)
            )
            tools_cnt = int(vk_local_sess.get("tool_calls", 0)) + int(rc_local_sess.get("tool_calls", 0))
            agent_label = "DUAL ENGINE"
            active_model = f"{vulkan_data.get('model') or 'Llama'} + {vllm_data.get('model') or 'vLLM'}"
            active_quant = f"(Vulkan :{vulkan_card['port']} + ROCm :{rocm_card['port']} · {local_status})"
            combined_served = int(vulkan_data.get("local_served_tokens", 0)) + int(vllm_data.get("local_served_tokens", 0))
            tokens_session = max(int(local_windows.get("SESSION", 0)), combined_served)
            prompt_tot = int(vk_local_sess.get("tokens_in", 0) or vulkan_data.get("local_prompt_tokens", 0)) + int(
                rc_local_sess.get("tokens_in", 0) or vllm_data.get("local_prompt_tokens", 0)
            )
            out_tok = int(vk_local_sess.get("tokens_out", 0) or vulkan_data.get("local_generated_tokens", 0)) + int(
                rc_local_sess.get("tokens_out", 0) or vllm_data.get("local_generated_tokens", 0)
            )
            rsn_tok = int(vk_local_sess.get("tokens_rsn", 0)) + int(rc_local_sess.get("tokens_rsn", 0))
            kv_cached = int(vk_local_sess.get("tokens_cache_read", 0) or vulkan_data.get("kv_cached_tokens", 0))
            ctx_used = int(vulkan_data.get("kv_used_tokens", 0))
            ctx_max = int(vulkan_data.get("kv_max_tokens", 65536))
            ctx_pct = max(int(vulkan_data.get("kv_pct", 0)), int(vllm_data.get("paged_cache_pct", 0)))
            ctx_free = max(0, ctx_max - ctx_used)
            ttft_source = "live"
            vk_badges_raw = vulkan_data.get("tuning_badges")
            vk_badges: List[str] = [str(x) for x in vk_badges_raw] if isinstance(vk_badges_raw, list) else []
            rc_flags_raw = rocm_card.get("flags")
            rc_flags_list: List[str] = [str(x) for x in rc_flags_raw] if isinstance(rc_flags_raw, list) else []
            hero_flags = list(dict.fromkeys([*vk_badges, *rc_flags_list]))[:8]
            hero_model_cfg = vulkan_data.get("model_config") or vllm_data.get("model_config")
        elif is_rocm:
            local_port = int(rocm_card["port"])
            secondary_port = int(vulkan_card["port"])
            hero_badge = "[ROCm 7.x]"
            local_status = (
                f"BATCH ({rc_running_reqs} req)"
                if rc_is_running
                else ("ONLINE · IDLE" if rc_online else "OFFLINE")
            )
            first_req = ow_reqs[0] if (ow_reqs and vllm_client["client_key"] == "webui") else {}
            active_title = (
                rc_local_sess.get("title")
                or first_req.get("prompt")
                or f"Session vLLM ROCm · {vllm_client['client_name']}"
            )
            workspace_dir = (
                rc_local_sess.get("directory")
                or rc_local_sess.get("cwd")
                or str(Path(__file__).resolve().parent.parent)
            )
            tools_cnt = int(rc_local_sess.get("tool_calls", 0)) or rc_running_reqs
            agent_label = str(rc_local_sess.get("agent") or "vLLM SERVER").upper()
            active_model = vllm_data.get("model", "vLLM Model")
            ctx_max = int(vllm_data.get("ctx_max_tokens") or 32768)
            ctx_pct = int(vllm_data.get("paged_cache_pct", 0))
            ctx_used = int(round((ctx_pct / 100.0) * ctx_max))
            ctx_free = max(0, ctx_max - ctx_used)
            q_vllm = (vllm_data.get("model_config") or {}).get("quant") or "ROCm 7.x"
            active_quant = f"({q_vllm} · {ctx_max:,} ctx · {local_status})".replace(",", " ")
            vllm_served = int(vllm_data.get("local_served_tokens", 0))
            tokens_session = (
                int(rc_local_sess.get("tokens_total", 0))
                or vllm_served
                or int(local_windows.get("SESSION", 0))
            )
            prompt_tot = int(rc_local_sess.get("tokens_in", 0) or vllm_data.get("local_prompt_tokens", 0))
            out_tok = int(rc_local_sess.get("tokens_out", 0) or vllm_data.get("local_generated_tokens", 0))
            rsn_tok = int(rc_local_sess.get("tokens_rsn", 0))
            apc_pct = float(vllm_data.get("prefix_cache_hit_pct", 0.0))
            kv_cached = int(rc_local_sess.get("tokens_cache_read", 0)) or (
                int(round(prompt_tot * (apc_pct / max(1.0, 100.0 - apc_pct))))
                if (prompt_tot > 0 and 0.0 < apc_pct < 100.0)
                else 0
            )
            ttft_source = "live" if rc_is_running else ("last_run" if ttft_sec > 0 else "idle")
            hero_flags = rocm_card.get("flags", [])
            hero_model_cfg = vllm_data.get("model_config")
        else:
            local_port = int(vulkan_card["port"])
            secondary_port = int(rocm_card["port"])
            hero_badge = str(vulkan_data.get("badge") or "[VULKAN]")
            local_status = str(vulkan_data.get("status_label") or "OFFLINE")
            local_sess = vk_local_sess

            active_title = local_sess.get("title") or "Session Locale (Prête)"
            workspace_dir = (
                local_sess.get("directory")
                or local_sess.get("cwd")
                or str(Path(__file__).resolve().parent.parent)
            )
            tools_cnt = int(local_sess.get("tool_calls", 0))
            agent_label = str(local_sess.get("agent") or "BUILD").upper()
            active_model = vulkan_data["model"] if vulkan_data.get("online") else local_sess.get("model", "Aucun modèle local")
            q_label = vulkan_data.get("quant") or "GGUF"
            active_quant = f"({q_label} · {vulkan_data['kv_max_tokens']:,} ctx · {local_status})".replace(",", " ")
            tokens_session = local_windows.get("SESSION", 0) or int(vulkan_data.get("local_served_tokens", 0))
            prompt_tot = int(local_sess.get("tokens_in", 0) or vulkan_data.get("local_prompt_tokens", 0))
            out_tok = int(local_sess.get("tokens_out", 0) or vulkan_data.get("local_generated_tokens", 0))
            rsn_tok = int(local_sess.get("tokens_rsn", 0))
            kv_cached = int(local_sess.get("tokens_cache_read", 0) or vulkan_data.get("kv_cached_tokens", 0))
            ctx_used = int(vulkan_data.get("kv_used_tokens", 0))
            ctx_max = int(vulkan_data.get("kv_max_tokens", 65536))
            ctx_pct = int(vulkan_data.get("kv_pct", 0))
            ctx_free = max(0, ctx_max - ctx_used)
            ttft_source = str(vulkan_data.get("ttft_source") or "idle")
            hero_flags = vulkan_data.get("tuning_badges", [])
            hero_model_cfg = vulkan_data.get("model_config")

        kv_denom = prompt_tot + kv_cached
        kv_hit_pct = round((kv_cached / kv_denom) * 100.0, 1) if kv_denom > 0 else 0.0
        rsn_ratio_pct = round((rsn_tok / max(1, out_tok + rsn_tok)) * 100) if (out_tok + rsn_tok) > 0 else 0
        loop_status = "WARN" if rsn_ratio_pct > 75 else "OK"

        reuse_flag = next((f for f in vulkan_data.get("flags", []) if f.startswith("Reuse ")), "")
        reuse_txt = f"--cache-reuse {reuse_flag.split()[-1]} actif" if reuse_flag else "Prefill local"
        if ttft_source == "est":
            ttft_sub = f"{reuse_txt} · est. batch"
        elif ttft_source == "last_run":
            ttft_sub = f"{reuse_txt} · dernier run"
        else:
            ttft_sub = reuse_txt

        hm_cloud_sess = sqlite_data.get("hermes", {}).get("latest_cloud_session") or hm_sess
        provider_name = str(hm_cloud_sess.get("provider") or "gemini").upper()
        cloud_model_name = str(hm_cloud_sess.get("model") or "gemini-4-hydrogen")

        active_chains = self._build_active_chains(
            services=services,
            sqlite_data=sqlite_data,
            vulkan_card=vulkan_card,
            rocm_card=rocm_card,
            extra_instances=extra_instances,
            provider_name=provider_name,
            cloud_model_name=cloud_model_name,
        )
        if active_chains:
            active_topology = int(active_chains[0].get("topo_num") or active_topology)

        return {
            "schema_version": "5.0.1",
            "timestamp": round(time.time(), 3),
            "active_topology": active_topology,
            "active_chains": active_chains,
            "timeframe": "SESSION",
            "service_ports": {
                "proxy": int(services["proxy"]["port"]),
                "vulkan": int(services["vulkan"]["port"]),
                "vllm": int(services["vllm_rocm"]["port"]),
                "webui": int(services["open_webui"]["port"]),
                "lemonade_admin": int(services["lemonade_admin"]["port"]),
                "ollama": int(services.get("ollama", {}).get("port", 11434)),
                "comfyui": int(services.get("comfyui", {}).get("port", 8188)),
            },
            "runtime_config": {
                "cpu_model": meta.get("cpu_model", "AMD Ryzen AI"),
                "gpu_model": meta.get("gpu_model", "Radeon GPU"),
                "gfx_arch": meta.get("gfx_arch", "gfx115x"),
                "backend": "hybrid" if is_hybrid else ("rocm" if (is_rocm or primary_is_rocm) else "vulkan"),
                "runtime": "hybrid" if is_hybrid else ("vllm" if is_rocm else "llama"),
                "port": int(rocm_card["port"] if is_rocm else vulkan_card["port"]),
                "provider_name": provider_name,
                "provider_tier": "API",
                "model_name": cloud_model_name,
                "hermes_profile": sqlite_data["cloud_quotas"].get("active_profile", "default"),
                "include_all_profiles": bool(sqlite_data["cloud_quotas"].get("include_all_profiles", False)),
                "config_file": self._config_file_name,
                "idle_baseline_watts": sysfs_raw.get("idle_baseline_watts", 12.0),
                "idle_baseline_source": sysfs_raw.get("idle_baseline_source", "fallback"),
                "platform_profile": sysfs_raw.get("platform_profile", "default"),
            },
            "session_hero": {
                "local_backend": local_backend,
                "hero_badge": hero_badge,
                "local_port": local_port,
                "secondary_port": secondary_port,
                "running_reqs": rc_running_reqs,
                "local_status": local_status,
                "active_model_title": active_model,
                "active_model_quant": active_quant,
                "active_task_title": active_title,
                "agent_mode": f"[{agent_label} MODE · {tools_cnt} tools]",
                "workspace_dir": workspace_dir,
                "tokens_total_session": tokens_session,
                "speed_tg_tps": tg_speed,
                "speed_pp_tps": pp_speed,
                "ttft_sec": ttft_sec,
                "ttft_source": ttft_source,
                "ttft_sub": ttft_sub,
                "tuning_flags": hero_flags,
                "local_model_config": hero_model_cfg,
            },
            "context_dna": {
                "ctx_used": ctx_used,
                "ctx_max": ctx_max,
                "ctx_pct": ctx_pct,
                "ctx_free": ctx_free,
                "kv_cached_tokens": kv_cached,
                "kv_hit_pct": kv_hit_pct,
                "prompt_in_delta": min(prompt_tot, ctx_used),
                "prompt_in_total": prompt_tot,
                "completion_out_tokens": out_tok,
                "reasoning_tokens": rsn_tok,
                "reasoning_ratio_pct": rsn_ratio_pct,
                "loop_detector_status": loop_status,
                "stop_tokens_active": True,
            },
            "apu_pool_128g": {
                "total_gb": apu_total_gb,
                "vulkan_gb": donut_vulkan_gb,
                "vulkan_pct": vulkan_pct,
                "vulkan_primary_gb": vulkan_tot_r,
                "rocm_gb": donut_rocm_gb,
                "rocm_allocated_gb": donut_rocm_gb,
                "rocm_pct": rocm_pct,
                "vllm_rocm_gb": rocm_tot_r,
                "vllm_rocm_pct": vllm_card_pct,
                "os_gb": round(os_gb, 1),
                "os_pct": os_pct,
                "free_gb": round(free_gb, 1),
                "free_pct": free_pct,
                "total_ai_gb": round(total_ai_gb, 1),
                "total_ai_pct": total_ai_pct,
                "gpu_vram_gtt_used_gb": sysfs_raw.get("gpu_vram_gtt_used_gb", round(vram_used + gtt_used, 2)),
                "gpu_vram_gtt_total_gb": sysfs_raw.get(
                    "gpu_vram_gtt_total_gb",
                    round(vram_total + float(sysfs_raw.get("gtt_total_gb", 0.0)), 2),
                ),
                "gpu_vram_gtt_free_gb": sysfs_raw.get("gpu_vram_gtt_free_gb", 0.0),
                "gpu_vram_gtt_pct": sysfs_raw.get("gpu_vram_gtt_pct", 0),
                "local_generated_tokens": int(vulkan_data.get("local_generated_tokens", 0))
                + int(vllm_data.get("local_generated_tokens", 0)),
                "local_served_tokens": int(vulkan_data.get("local_served_tokens", 0))
                + int(vllm_data.get("local_served_tokens", 0)),
            },
            "inference_engines": {
                "vulkan": vulkan_card,
                "rocm": rocm_card,
                "extra_instances": extra_instances,
                "multimodal_apis": multimodal_apis,
            },
            "multimodal_apis": multimodal_apis,
            "hardware_amd": sysfs_raw,
            "cloud_quotas": sqlite_data["cloud_quotas"],
            "local_sessions": sqlite_data.get("local_sessions") or [],
            "local_cumul_windows": sqlite_data.get("local_cumul_windows")
            or {"1H": 0, "4H": 0, "24H": 0, "sessions_1H": 0, "sessions_4H": 0, "sessions_24H": 0},
            "time_windows": sqlite_data["time_windows"],
            "local_time_windows": local_windows,
        }

    def _update_multimodal_metering(
        self,
        extra_instances: List[Dict[str, Any]],
        active_w: float,
        eur_per_kwh: float,
    ) -> List[Dict[str, Any]]:
        """
        Chronométrage sur front is_busy, intégration énergétique (J/req · €) et
        fenêtres glissantes (Session / 1H) pour les moteurs multimodaux & API spécialisées.
        """
        now = time.time()
        mono_now = time.monotonic()
        cutoff_1h = now - 3600.0
        seen_keys: set[str] = set()
        multimodal_list: List[Dict[str, Any]] = []

        for inst in extra_instances:
            m_type = str(inst.get("model_type") or "").strip().lower()
            m_recipe = str(inst.get("recipe") or "").strip().lower()
            if "is_llm" in inst:
                is_llm = bool(inst["is_llm"])
            else:
                is_llm = m_type in ("llm", "vlm", "chat", "") and m_recipe in (
                    "llamacpp",
                    "vllm",
                    "ollama",
                    "",
                )
            inst["is_llm"] = is_llm

            model_id = str(inst.get("model") or "").strip()
            eng_upper = str(inst.get("engine") or "LOCAL").strip().upper()
            custom_key = str(inst.get("meter_key") or "").strip()
            if custom_key:
                key = custom_key
            elif eng_upper == "COMFYUI":
                key = f"COMFYUI:{inst.get('port', 8188)}"
            elif model_id:
                key = f"{eng_upper}::{m_recipe}::{model_id}"
            else:
                key = f"{eng_upper}::{m_recipe}::port-{inst.get('port', 0)}"
            seen_keys.add(key)

            prom_req = int(inst.get("prom_requests_total") or 0)
            prom_in_tok = int(inst.get("prom_input_tokens_total") or 0)
            is_busy = bool(inst.get("is_busy", False))
            proc_up = inst.get("proc_uptime_sec")

            st = self._multimodal_meter.get(key)
            if st is None:
                st = {
                    "is_llm": is_llm,
                    "prev_prom_req": prom_req,
                    "prev_prom_in_tok": prom_in_tok,
                    "direct_extra_reqs": 0,
                    "pending_direct_ts": None,
                    "req_events_1h": [],
                    "in_tok_events_1h": [],
                    "was_busy": False,
                    "run_start_mono": None,
                    "run_prom_req_start": prom_req,
                    "watt_samples": [],
                    "last_run_sec": 0.0,
                    "last_run_joules": 0.0,
                    "last_run_wh": 0.0,
                    "last_run_cost_eur": 0.0,
                    "last_run_avg_w": 0.0,
                    "last_run_ts": 0.0,
                    "session_joules": 0.0,
                    "session_cost_eur": 0.0,
                    "snapshot": {},
                }
                if prom_req > 0 and (proc_up is None or int(proc_up) <= 3600):
                    st["req_events_1h"].append((now, prom_req))
                    if prom_in_tok > 0:
                        st["in_tok_events_1h"].append((now, prom_in_tok))
                self._multimodal_meter[key] = st

            st["is_llm"] = is_llm
            delta_req = (
                (prom_req - st["prev_prom_req"])
                if prom_req >= st["prev_prom_req"]
                else prom_req
            )
            st["prev_prom_req"] = prom_req
            if delta_req > 0:
                st["req_events_1h"].append((now, delta_req))
                if st["pending_direct_ts"] is not None:
                    st["pending_direct_ts"] = None

            if st["pending_direct_ts"] is not None and (now - float(st["pending_direct_ts"])) >= 1.8:
                st["direct_extra_reqs"] += 1
                st["req_events_1h"].append((float(st["pending_direct_ts"]), 1))
                st["pending_direct_ts"] = None

            delta_in_tok = (
                (prom_in_tok - st["prev_prom_in_tok"])
                if prom_in_tok >= st["prev_prom_in_tok"]
                else prom_in_tok
            )
            st["prev_prom_in_tok"] = prom_in_tok
            if delta_in_tok > 0:
                st["in_tok_events_1h"].append((now, delta_in_tok))

            live_run_sec = 0.0
            live_run_joules = 0.0
            live_run_cost_eur = 0.0
            if is_busy:
                if not st["was_busy"]:
                    st["was_busy"] = True
                    st["run_start_mono"] = mono_now
                    st["run_prom_req_start"] = prom_req
                    st["watt_samples"] = []
                if active_w > 0:
                    st["watt_samples"].append(active_w)
                start_m = float(st["run_start_mono"]) if st["run_start_mono"] is not None else mono_now
                live_run_sec = round(max(0.1, mono_now - start_m), 1)
                avg_w = (
                    (sum(st["watt_samples"]) / len(st["watt_samples"]))
                    if st["watt_samples"]
                    else active_w
                )
                live_run_joules = round(max(0.0, avg_w * live_run_sec), 1)
                live_run_cost_eur = round((live_run_joules / 3_600_000.0) * eur_per_kwh, 6)
            elif st["was_busy"]:
                start_m = (
                    float(st["run_start_mono"])
                    if st["run_start_mono"] is not None
                    else (mono_now - 1.0)
                )
                dur_s = round(max(0.5, mono_now - start_m), 1)
                avg_w = (
                    (sum(st["watt_samples"]) / len(st["watt_samples"]))
                    if st["watt_samples"]
                    else active_w
                )
                joules = round(max(0.0, avg_w * dur_s), 1)
                wh = round(joules / 3600.0, 4)
                cost_eur = round((joules / 3_600_000.0) * eur_per_kwh, 6)
                st["last_run_sec"] = dur_s
                st["last_run_joules"] = joules
                st["last_run_wh"] = wh
                st["last_run_cost_eur"] = cost_eur
                st["last_run_avg_w"] = round(avg_w, 1)
                st["last_run_ts"] = now
                st["session_joules"] = round(float(st["session_joules"]) + joules, 1)
                st["session_cost_eur"] = round(float(st["session_cost_eur"]) + cost_eur, 6)
                st["was_busy"] = False
                st["run_start_mono"] = None
                st["watt_samples"] = []
                if prom_req <= int(st["run_prom_req_start"]) and delta_req == 0:
                    st["pending_direct_ts"] = now

            st["req_events_1h"] = [(t, c) for (t, c) in st["req_events_1h"] if t >= cutoff_1h]
            st["in_tok_events_1h"] = [(t, c) for (t, c) in st["in_tok_events_1h"] if t >= cutoff_1h]

            pending_bonus = 1 if st["pending_direct_ts"] is not None else 0
            req_session = prom_req + int(st["direct_extra_reqs"]) + pending_bonus
            req_1h = sum(c for _, c in st["req_events_1h"]) + pending_bonus
            in_tok_session = prom_in_tok
            in_tok_1h = sum(c for _, c in st["in_tok_events_1h"])

            inst["requests_session"] = req_session
            inst["requests_1h"] = req_1h
            inst["input_tokens_session"] = in_tok_session
            inst["input_tokens_1h"] = in_tok_1h
            inst["live_run_sec"] = live_run_sec
            inst["live_run_joules"] = live_run_joules
            inst["live_run_cost_eur"] = live_run_cost_eur
            inst["last_run_sec"] = st["last_run_sec"]
            inst["last_run_joules"] = st["last_run_joules"]
            inst["last_run_wh"] = st["last_run_wh"]
            inst["last_run_cost_eur"] = st["last_run_cost_eur"]
            inst["last_run_avg_w"] = st["last_run_avg_w"]
            inst["last_run_ts"] = st["last_run_ts"]
            inst["session_joules"] = st["session_joules"]
            inst["session_cost_eur"] = st["session_cost_eur"]

            st["snapshot"] = dict(inst)
            if not is_llm:
                multimodal_list.append(dict(inst))

        # Conserver dans Option B les moteurs non-LLM ayant servi >= 1 requête en session même après éviction UMA
        for key, st in self._multimodal_meter.items():
            if key in seen_keys or st.get("is_llm", True):
                continue
            if st.get("was_busy"):
                st["was_busy"] = False
                st["run_start_mono"] = None
                st["watt_samples"] = []
            st["req_events_1h"] = [(t, c) for (t, c) in st["req_events_1h"] if t >= cutoff_1h]
            st["in_tok_events_1h"] = [(t, c) for (t, c) in st["in_tok_events_1h"] if t >= cutoff_1h]
            req_session = int(st["prev_prom_req"]) + int(st["direct_extra_reqs"])
            if req_session <= 0 or not st.get("snapshot"):
                continue
            ev = dict(st["snapshot"])
            ev["online"] = False
            ev["is_busy"] = False
            ev["status"] = "EVICTED"
            ev["uma_alloc_gb"] = 0.0
            ev["live_run_sec"] = 0.0
            ev["live_run_joules"] = 0.0
            ev["live_run_cost_eur"] = 0.0
            ev["requests_session"] = req_session
            ev["requests_1h"] = sum(c for _, c in st["req_events_1h"])
            ev["input_tokens_1h"] = sum(c for _, c in st["in_tok_events_1h"])
            multimodal_list.append(ev)

        return multimodal_list

    @staticmethod
    def _detect_live_opencode_process() -> tuple[bool, bool]:
        """
        Inspecte /proc (stdlib pure, zéro subprocess) pour savoir :
        1) si un processus CLI `opencode` est actif en ce moment (hors proxy python),
        2) s'il a un processus `hermes` dans sa chaîne de parents PPID (délégation hybride).
        """
        uid = os.getuid()
        opencode_pids: List[int] = []
        ppid_map: Dict[int, int] = {}
        comm_map: Dict[int, str] = {}

        proc_root = Path("/proc")
        if not proc_root.exists():
            return False, False

        for entry in proc_root.iterdir():
            name = entry.name
            if not name.isdigit():
                continue
            pid = int(name)
            try:
                if entry.stat().st_uid != uid:
                    continue
                raw_cmd = (entry / "cmdline").read_bytes()
                if not raw_cmd:
                    continue
                parts = [p.decode("utf-8", errors="ignore") for p in raw_cmd.split(b"\x00") if p]
                if not parts:
                    continue
                exe_base = Path(parts[0]).name.lower()
                joined = " ".join(parts).lower()
                comm_map[pid] = joined
                stat_txt = (entry / "stat").read_text(encoding="utf-8", errors="ignore")
                rparen = stat_txt.rfind(")")
                if rparen != -1:
                    fields = stat_txt[rparen + 2 :].split()
                    if len(fields) >= 2 and fields[1].isdigit():
                        ppid_map[pid] = int(fields[1])

                is_proxy = "opencode-proxy" in joined or "lemonade-opencode-proxy" in joined
                if not is_proxy and (
                    exe_base == "opencode"
                    or any(Path(a).name.lower() == "opencode" for a in parts[:3])
                ):
                    opencode_pids.append(pid)
            except OSError:
                continue

        if not opencode_pids:
            return False, False

        for oc_pid in opencode_pids:
            cur = ppid_map.get(oc_pid, 0)
            hops = 0
            while cur > 1 and hops < 12:
                parent_cmd = comm_map.get(cur, "")
                if "hermes" in parent_cmd:
                    return True, True
                cur = ppid_map.get(cur, 0)
                hops += 1

        return True, False

    def _build_active_chains(
        self,
        services: Dict[str, Any],
        sqlite_data: Dict[str, Any],
        vulkan_card: Dict[str, Any],
        rocm_card: Dict[str, Any],
        extra_instances: List[Dict[str, Any]],
        provider_name: str,
        cloud_model_name: str,
    ) -> List[Dict[str, Any]]:
        """Construire dynamiquement toutes les chaînes d'exécution actives ou chaudes en parallèle."""
        chains: List[Dict[str, Any]] = []
        proxy_port = int(services["proxy"]["port"])
        vk_port = int(services["vulkan"]["port"])
        vllm_port = int(services["vllm_rocm"]["port"])
        webui_port = int(services["open_webui"]["port"])
        oc_proc_live, oc_from_hermes_ppid = self._detect_live_opencode_process()

        # 1. Filière Cloud API (Hermes multi-profils / OpenCode Cloud)
        cq = sqlite_data.get("cloud_quotas") or {}
        c_sessions = list(cq.get("sessions") or [])
        active_c = [s for s in c_sessions if s.get("status") == "ACTIVE"]
        warm_c = [s for s in c_sessions if s.get("status") == "OPEN" and float(s.get("age_sec") or 999999) <= 7200]
        recent_c = [s for s in c_sessions if float(s.get("age_sec") or 999999) <= 1800]
        tpm_60s = int(cq.get("tpm_sliding_60s") or 0)
        tpm_ceil = max(1, int(cq.get("tpm_ceiling") or 2_000_000))
        tpm_pct = int(cq.get("tpm_pct") or 0)
        cloud_live = bool(active_c or tpm_60s > 0)
        cloud_ready = bool(not cloud_live and (warm_c or recent_c))

        if cloud_live or cloud_ready:
            rel_c = list(active_c) + [s for s in warm_c if s not in active_c]
            if not rel_c:
                rel_c = recent_c or c_sessions[:1]
            hermes_profs: List[str] = []
            models_c: List[str] = []
            has_oc_cloud = False
            for s in rel_c:
                if s.get("source") == "opencode":
                    has_oc_cloud = True
                else:
                    p_lbl = str(s.get("profile") or "default")
                    if p_lbl not in hermes_profs:
                        hermes_profs.append(p_lbl)
                m_lbl = str(s.get("model") or "")
                if m_lbl and m_lbl not in models_c:
                    models_c.append(m_lbl)

            profs_joined = " · ".join(hermes_profs[:3]) or "default"
            if hermes_profs and has_oc_cloud:
                c_client_name = "HERMES + OPENCODE"
                c_client_sub = f"Profils: {profs_joined}"
                c_sub_i18n: Dict[str, Any] = {"key": "pipeline.node.profile_multi", "params": {"profiles": profs_joined}}
                c_client_icon = "fa-terminal"
            elif has_oc_cloud:
                c_client_name = "OPENCODE CLI"
                c_client_sub = "Session Cloud Directe"
                c_sub_i18n = {"key": "pipeline.node.cloud_direct", "params": {}}
                c_client_icon = "fa-code"
            else:
                c_client_name = "HERMES CLI"
                is_multi_p = len(hermes_profs) > 1
                p_prefix = "Profils" if is_multi_p else "Profil"
                c_client_sub = f"{p_prefix}: {profs_joined}"
                c_sub_i18n = {
                    "key": "pipeline.node.profile_multi" if is_multi_p else "pipeline.node.profile_single",
                    "params": {"profiles": profs_joined},
                }
                c_client_icon = "fa-terminal"

            tot_tools_c = sum(int(s.get("tool_calls") or 0) for s in rel_c)
            c_client_meta = f"{tot_tools_c} tools · {len(rel_c)} session{'s' if len(rel_c) > 1 else ''}"
            c_meta_i18n = {"key": "pipeline.node.tools_sessions", "params": {"tools": tot_tools_c, "count": len(rel_c)}}
            prov_raw = str((rel_c[0].get("provider") if rel_c else "") or provider_name or "CLOUD")
            prov_clean = prov_raw.split(":")[0].split("/")[0].upper()
            mod_sub = (
                models_c[0]
                if len(models_c) == 1
                else (f"{models_c[0]} +{len(models_c) - 1}" if models_c else cloud_model_name)
            )
            c_state = "LIVE" if cloud_live else "READY"
            chains.append(
                {
                    "id": "cloud_api",
                    "topo_num": 4,
                    "accent": "amber",
                    "state": c_state,
                    "short_label": f"CLOUD {prov_clean}",
                    "label": f"{c_client_name} ({'·'.join(hermes_profs[:2]) or 'cloud'}) ──► {prov_clean} API ({mod_sub})",
                    "nodes": [
                        {
                            "key": "hermes_cloud",
                            "icon": c_client_icon,
                            "color": "violet" if (has_oc_cloud and not hermes_profs) else "indigo",
                            "name": c_client_name,
                            "sub": c_client_sub,
                            "sub_i18n": c_sub_i18n,
                            "meta": c_client_meta,
                            "meta_i18n": c_meta_i18n,
                            "status": "ACTIVE" if cloud_live else "OPEN",
                            "live": cloud_live,
                        },
                        {
                            "key": "cloud",
                            "icon": "fa-cloud",
                            "color": "amber",
                            "name": f"{prov_clean} (API)",
                            "sub": mod_sub,
                            "meta": f"TPM {tpm_60s / 1e6:.2f}M / {tpm_ceil / 1e6:.1f}M ({tpm_pct}%)",
                            "status": "CLOUD · RUN" if cloud_live else "CLOUD · READY",
                            "live": cloud_live,
                        },
                    ],
                }
            )

        # 2. Filière Locale Vulkan / Lemonade (:13306 -> :8001)
        vk_online = bool(vulkan_card.get("online", False))
        vk_status = str(vulkan_card.get("status_label") or "OFFLINE")
        vk_running = vk_online and ("RUN" in vk_status.upper() or int(vulkan_card.get("slots_active") or 0) > 0)
        l_sessions = list(sqlite_data.get("local_sessions") or [])
        active_l = [s for s in l_sessions if s.get("status") == "ACTIVE"]
        # P2 : maintien LIVE pendant les appels d'outils entre 2 tours (<= 45s ou binaire opencode actif)
        very_recent_l = [s for s in l_sessions if float(s.get("age_sec") or 999999) <= 45.0]
        warm_l = [s for s in l_sessions if s.get("status") == "OPEN" and float(s.get("age_sec") or 999999) <= 3600]
        ow_info = sqlite_data.get("openwebui") or {}
        ow_age = (time.time() - float(ow_info.get("latest_ts") or 0.0)) if float(ow_info.get("latest_ts") or 0.0) > 0 else 999999.0
        ow_active_on_vk = bool(vk_online and not bool(rocm_card.get("online", False)) and ow_age <= 60.0)
        ow_warm_on_vk = bool(vk_online and not bool(rocm_card.get("online", False)) and ow_age <= 3600.0)
        vk_live = bool(vk_running or active_l or (vk_online and (bool(very_recent_l) or oc_proc_live)) or ow_active_on_vk)
        vk_ready = bool(not vk_live and (vk_online or warm_l or ow_warm_on_vk))

        if vk_live or vk_ready:
            recent_l = (
                active_l
                or very_recent_l
                or warm_l
                or [s for s in l_sessions if float(s.get("age_sec") or 999999) <= 3600]
                or l_sessions[:1]
            )
            hm_loc = [s for s in recent_l if s.get("source") == "hermes"]
            oc_loc = [s for s in recent_l if s.get("source") == "opencode"]

            # P1 : détection d'orchestration hybride Hermes (Cloud) ──► OpenCode (Local)
            hm_cloud_candidates = [s for s in c_sessions if s.get("source") == "hermes"]
            hybrid_hm_sessions: List[Dict[str, Any]] = []
            if oc_loc and not hm_loc and hm_cloud_candidates:
                oc_ref = oc_loc[0]
                oc_start = float(oc_ref.get("started_at") or 0.0)
                oc_upd = float(oc_ref.get("updated_at") or 0.0)
                for hs in hm_cloud_candidates:
                    h_start = float(hs.get("started_at") or 0.0)
                    h_upd = float(hs.get("updated_at") or 0.0)
                    overlaps_run = h_start > 0 and oc_start > 0 and (h_start - 60.0) <= oc_start <= (h_upd + 120.0)
                    same_minute = oc_upd > 0 and h_upd > 0 and abs(h_upd - oc_upd) <= 300.0
                    if oc_from_hermes_ppid or overlaps_run or same_minute:
                        hybrid_hm_sessions.append(hs)

            vk_nodes: List[Dict[str, Any]] = []
            vk_topo = 1
            chain_head_lbl = "LOCALHOST"

            if (hm_loc and oc_loc) or (hybrid_hm_sessions and oc_loc):
                is_hybrid = bool(hybrid_hm_sessions and not hm_loc)
                src_hm = hm_loc if hm_loc else hybrid_hm_sessions
                profs_l = list(dict.fromkeys(str(s.get("profile") or "default") for s in src_hm))
                profs_str = " · ".join(profs_l[:2]) or "default"
                tools_hm = sum(int(s.get("tool_calls") or 0) for s in src_hm)
                tools_oc = sum(int(s.get("tool_calls") or 0) for s in oc_loc)
                chain_head_lbl = f"HERMES ({'·'.join(profs_l[:2])}) ──► OPENCODE"
                vk_nodes.append(
                    {
                        "key": "hermes_local",
                        "icon": "fa-terminal",
                        "color": "indigo",
                        "name": "HERMES CLI",
                        "sub": f"Profil: {profs_str}",
                        "sub_i18n": {"key": "pipeline.node.profile_single", "params": {"profiles": profs_str}},
                        "meta": "Orchestrateur Hybride (Cloud ➔ Local)" if is_hybrid else f"{tools_hm} tools · Orchestrateur",
                        "meta_i18n": (
                            {"key": "pipeline.node.orchestrator_hybrid", "params": {}}
                            if is_hybrid
                            else {"key": "pipeline.node.orchestrator", "params": {"tools": tools_hm}}
                        ),
                        "status": "ACTIVE" if (vk_live or (is_hybrid and cloud_live)) else "READY",
                        "live": vk_live,
                    }
                )
                vk_nodes.append(
                    {
                        "key": "opencode_local",
                        "icon": "fa-code",
                        "color": "violet",
                        "name": "OPENCODE",
                        "sub": "Agent Build / Code",
                        "sub_i18n": {"key": "pipeline.node.agent_build", "params": {}},
                        "meta": f"{tools_oc} tools · Local",
                        "meta_i18n": {"key": "pipeline.node.tools_local", "params": {"tools": tools_oc}},
                        "status": "ACTIVE" if vk_live else "IDLE",
                        "live": vk_live,
                    }
                )
            elif hm_loc:
                profs_l = list(dict.fromkeys(str(s.get("profile") or "default") for s in hm_loc))
                profs_str = " · ".join(profs_l[:2]) or "default"
                tools_hm = sum(int(s.get("tool_calls") or 0) for s in hm_loc)
                chain_head_lbl = f"HERMES ({'·'.join(profs_l[:2])})"
                vk_nodes.append(
                    {
                        "key": "hermes_local",
                        "icon": "fa-terminal",
                        "color": "indigo",
                        "name": "HERMES CLI",
                        "sub": f"Profil: {profs_str}",
                        "sub_i18n": {"key": "pipeline.node.profile_single", "params": {"profiles": profs_str}},
                        "meta": f"{tools_hm} tools · Session Locale",
                        "meta_i18n": {"key": "pipeline.node.session_local", "params": {"tools": tools_hm}},
                        "status": "ACTIVE" if vk_live else "OPEN",
                        "live": vk_live,
                    }
                )
            elif oc_loc or oc_proc_live:
                vk_topo = 2
                tools_oc = sum(int(s.get("tool_calls") or 0) for s in oc_loc)
                chain_head_lbl = "OPENCODE CLI"
                vk_nodes.append(
                    {
                        "key": "opencode_direct",
                        "icon": "fa-code",
                        "color": "violet",
                        "name": "OPENCODE CLI",
                        "sub": "Session TUI Autonome",
                        "sub_i18n": {"key": "pipeline.node.tui_direct", "params": {}},
                        "meta": f"{tools_oc} tools · Direct",
                        "meta_i18n": {"key": "pipeline.node.tools_direct", "params": {"tools": tools_oc}},
                        "status": "ACTIVE" if vk_live else "IDLE",
                        "live": vk_live,
                    }
                )
            elif ow_warm_on_vk or ow_active_on_vk:
                ow_reqs = ow_info.get("requests") or []
                first_prompt = str(ow_reqs[0].get("prompt") or "").strip() if ow_reqs else ""
                chain_head_lbl = f"OPENWEBUI :{webui_port}"
                vk_nodes.append(
                    {
                        "key": "webui_vk",
                        "icon": "fa-globe",
                        "color": "pink",
                        "name": f"OPEN WEBUI :{webui_port}",
                        "sub": first_prompt or "Portail Chat Local",
                        "sub_i18n": None if first_prompt else {"key": "pipeline.node.webui_chat", "params": {}},
                        "meta": f"{len(ow_reqs)} session(s) Web",
                        "meta_i18n": {"key": "pipeline.node.webui_sessions", "params": {"count": len(ow_reqs)}},
                        "status": "ACTIVE" if vk_live else "READY",
                        "live": vk_live,
                    }
                )
            else:
                chain_head_lbl = "LOCALHOST"
                vk_nodes.append(
                    {
                        "key": "local_client",
                        "icon": "fa-network-wired",
                        "color": "cyan",
                        "name": "LOCALHOST",
                        "sub": "API OpenAI-compatible",
                        "sub_i18n": {"key": "pipeline.node.openai_api", "params": {}},
                        "meta": "Moteur chargé en mémoire",
                        "meta_i18n": {"key": "pipeline.node.loaded_mem", "params": {}},
                        "status": "IDLE",
                        "live": False,
                    }
                )

            vk_kv_pct = int(vulkan_card.get("kv_pct") or 0)
            vk_spd = float(vulkan_card.get("speed_tps") or 0.0)
            vk_mod = str(vulkan_card.get("model") or "Modèle Vulkan")
            vk_nodes.append(
                {
                    "key": "proxy",
                    "icon": "fa-arrows-left-right-to-line",
                    "color": "teal",
                    "name": f"PROXY :{proxy_port}",
                    "sub": "Routeur Lemonade",
                    "sub_i18n": {"key": "pipeline.node.lemonade_router", "params": {}},
                    "meta": "Flux SSE · OpenAI v1",
                    "meta_i18n": {"key": "pipeline.node.sse_stream", "params": {}},
                    "status": "STREAM" if vk_live else "READY",
                    "live": vk_live,
                }
            )
            vk_nodes.append(
                {
                    "key": "vulkan",
                    "icon": "fa-microchip",
                    "color": "sky",
                    "name": f"VULKAN :{vk_port}",
                    "sub": vk_mod,
                    "meta": f"KV {vk_kv_pct}% · {vk_spd:.1f} t/s",
                    "status": vk_status if vk_online else "OFFLINE",
                    "live": vk_live,
                }
            )
            chains.append(
                {
                    "id": "local_vulkan",
                    "topo_num": vk_topo,
                    "accent": "sky",
                    "state": "LIVE" if vk_live else "READY",
                    "short_label": f"VULKAN :{vk_port}",
                    "label": f"{chain_head_lbl} ──► PROXY :{proxy_port} ──► VULKAN :{vk_port} ({vk_mod})",
                    "nodes": vk_nodes,
                }
            )

        # 3. Filière Locale ROCm / vLLM (:8000, client dynamique Hermes / OpenCode / OpenWebUI / API Direct)
        rc_online = bool(rocm_card.get("online", False))
        rc_reqs = int(rocm_card.get("running_reqs") or 0)
        rc_client_key = str(rocm_card.get("client_key") or "api_direct")
        raw_rc_sess = rocm_card.get("client_session")
        rc_client_sess: Dict[str, Any] = raw_rc_sess if isinstance(raw_rc_sess, dict) else {}
        rc_upd_ts = float(rc_client_sess.get("updated_at") or 0.0)
        rc_sess_age = (time.time() - rc_upd_ts) if rc_upd_ts > 0.0 else 999999.0
        rc_ow_live = bool(rc_online and rc_client_key == "webui" and ow_age <= 45.0)
        rc_cli_live = bool(rc_online and rc_client_key in ("hermes", "opencode") and rc_sess_age <= 45.0)
        rc_live = bool(rc_online and (rc_reqs > 0 or rc_ow_live or rc_cli_live))
        rc_ready = bool(rc_online and not rc_live)

        if rc_live or rc_ready:
            rc_paged = int(rocm_card.get("paged_cache_pct") or 0)
            rc_spd = float(rocm_card.get("speed_tps") or 0.0)
            rc_mod = str(rocm_card.get("model") or "vLLM ROCm")
            vllm_req_cnt = len(rocm_card.get("vllm_requests") or [])
            if rc_client_key == "hermes":
                prof_rc = str(rc_client_sess.get("profile") or "default")
                tools_rc = int(rc_client_sess.get("tool_calls") or 0)
                rc_head_lbl = f"HERMES ({prof_rc})"
                rc_head_node: Dict[str, Any] = {
                    "key": "hermes_rocm",
                    "icon": "fa-terminal",
                    "color": "indigo",
                    "name": "HERMES CLI",
                    "sub": f"Profil: {prof_rc}",
                    "sub_i18n": {"key": "pipeline.node.profile_single", "params": {"profiles": prof_rc}},
                    "meta": f"{tools_rc} tools · Session Locale",
                    "meta_i18n": {"key": "pipeline.node.session_local", "params": {"tools": tools_rc}},
                    "status": "ACTIVE" if rc_live else "OPEN",
                    "live": rc_live,
                }
            elif rc_client_key == "opencode":
                tools_rc = int(rc_client_sess.get("tool_calls") or 0)
                rc_head_lbl = "OPENCODE CLI"
                rc_head_node = {
                    "key": "opencode_rocm",
                    "icon": "fa-code",
                    "color": "violet",
                    "name": "OPENCODE CLI",
                    "sub": "Session TUI Autonome",
                    "sub_i18n": {"key": "pipeline.node.tui_direct", "params": {}},
                    "meta": f"{tools_rc} tools · Direct",
                    "meta_i18n": {"key": "pipeline.node.tools_direct", "params": {"tools": tools_rc}},
                    "status": "ACTIVE" if rc_live else "IDLE",
                    "live": rc_live,
                }
            elif rc_client_key == "webui":
                rc_head_lbl = f"OPENWEBUI :{webui_port}"
                rc_head_node = {
                    "key": "webui",
                    "icon": "fa-globe",
                    "color": "pink",
                    "name": f"OPEN WEBUI :{webui_port}",
                    "sub": "Portail Multi-Utilisateurs",
                    "sub_i18n": {"key": "pipeline.node.webui_multi", "params": {}},
                    "meta": f"{vllm_req_cnt} session(s) Web",
                    "meta_i18n": {"key": "pipeline.node.webui_sessions", "params": {"count": vllm_req_cnt}},
                    "status": f"{max(1, rc_reqs)} REQ" if rc_live else "READY",
                    "live": rc_live,
                }
            else:
                rc_head_lbl = "LOCALHOST"
                rc_head_node = {
                    "key": "rocm_client",
                    "icon": "fa-network-wired",
                    "color": "cyan",
                    "name": "LOCALHOST",
                    "sub": "API OpenAI-compatible",
                    "sub_i18n": {"key": "pipeline.node.openai_api", "params": {}},
                    "meta": "Moteur chargé en mémoire",
                    "meta_i18n": {"key": "pipeline.node.loaded_mem", "params": {}},
                    "status": f"{max(1, rc_reqs)} REQ" if rc_live else "READY",
                    "live": rc_live,
                }
            chains.append(
                {
                    "id": "local_rocm",
                    "topo_num": 3,
                    "accent": "fuchsia",
                    "state": "LIVE" if rc_live else "READY",
                    "short_label": f"ROCM :{vllm_port}",
                    "label": f"{rc_head_lbl} ──► VLLM ROCM :{vllm_port} ({rc_mod})",
                    "nodes": [
                        rc_head_node,
                        {
                            "key": "vllm",
                            "icon": "fa-layer-group",
                            "color": "fuchsia",
                            "name": f"VLLM ROCM :{vllm_port}",
                            "sub": rc_mod,
                            "meta": f"Paged {rc_paged}% · {rc_spd:.1f} t/s",
                            "status": f"BATCH ({max(1, rc_reqs)} req)" if rc_live else "IDLE",
                            "live": rc_live,
                        },
                    ],
                }
            )

        # 4. Filières Moteurs Additionnels (Ollama / instances Lemonade supplémentaires / ComfyUI)
        for inst in extra_instances:
            if not inst.get("online", True):
                continue
            alloc_gb = float(inst.get("uma_alloc_gb") or 0.0)
            st_raw = str(inst.get("status") or ("RUN" if inst.get("is_busy") else "IDLE")).upper()
            e_live = bool(inst.get("is_busy")) or ("RUN" in st_raw) or ("ACTIVE" in st_raw)
            has_model = bool(str(inst.get("model") or "").strip())
            if alloc_gb <= 0.0 and not e_live and not has_model:
                continue
            e_port = inst.get("port") or 11434
            e_eng = str(inst.get("engine") or "ENGINE").upper()
            e_recipe = str(inst.get("recipe") or "").strip().lower()
            e_type = str(inst.get("model_type") or "").strip().lower()
            e_mod = str(inst.get("model") or "Modèle Local")
            node_name = f"{e_eng} · ({e_recipe}) :{e_port}" if e_recipe else f"{e_eng} :{e_port}"
            eng_color = (
                "lime"
                if ("LEMONADE" in e_eng or "COMFYUI" in e_eng or not inst.get("is_llm", True))
                else "stone"
            )
            if e_type == "video":
                extra_icon = "fa-film"
            elif e_type in ("audio", "music", "tts", "transcription"):
                extra_icon = "fa-music"
            elif e_type == "image":
                extra_icon = "fa-image"
            else:
                extra_icon = "fa-server"
            if inst.get("uma_estimated") and alloc_gb > 0:
                uma_txt = f"~{alloc_gb:.1f} Go est."
            else:
                uma_txt = f"UMA {alloc_gb:.1f} Go"
            req_cnt = int(inst.get("requests_session") or 0)
            req_part = f" · {req_cnt} req" if (not inst.get("is_llm", True) and req_cnt > 0) else ""
            meta_txt = f"{e_type}{req_part} · {uma_txt}" if e_type else f"{uma_txt}{req_part}"
            chains.append(
                {
                    "id": f"extra_{e_port}",
                    "topo_num": 2,
                    "accent": eng_color,
                    "state": "LIVE" if e_live else "READY",
                    "short_label": f"{e_eng} :{e_port}",
                    "label": f"LOCALHOST ──► {node_name} ({e_mod})",
                    "nodes": [
                        {
                            "key": f"client_{e_port}",
                            "icon": "fa-network-wired",
                            "color": "cyan",
                            "name": "LOCALHOST",
                            "sub": "API Locale Directe",
                            "sub_i18n": {"key": "pipeline.node.local_api", "params": {}},
                            "meta": "Requête HTTP locale",
                            "meta_i18n": {"key": "pipeline.node.local_http", "params": {}},
                            "status": "ACTIVE" if e_live else "READY",
                            "live": e_live,
                        },
                        {
                            "key": f"extra_{e_port}",
                            "icon": extra_icon,
                            "color": eng_color,
                            "name": node_name,
                            "sub": e_mod,
                            "meta": meta_txt,
                            "status": st_raw,
                            "live": e_live,
                        },
                    ],
                }
            )

        # Trier : chaînes LIVE en tête, puis READY
        chains.sort(key=lambda c: 0 if c.get("state") == "LIVE" else 1)
        return chains

    def _resolve_vllm_client(
        self,
        sqlite_data: Dict[str, Any],
        vllm_data: Dict[str, Any],
        vk_online: bool,
        services: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Attribuer dynamiquement le client actif sur vLLM (:8000) et séparer les horodatages SQLite Vulkan vs ROCm."""
        now_ts = time.time()
        vllm_port = int(services.get("vllm_rocm", {}).get("port", 8000))
        webui_port = int(services.get("open_webui", {}).get("port", 8080))
        vllm_online = bool(vllm_data.get("online", False))
        vllm_mod_low = str(vllm_data.get("model") or "").strip().lower()
        valid_vllm_mod = bool(
            vllm_online
            and vllm_mod_low
            and vllm_mod_low not in ("vllm model", "offline", "aucun modèle local", "none")
        )

        local_sessions = sqlite_data.get("local_sessions") or []
        rc_sessions: List[Dict[str, Any]] = []
        vk_sessions: List[Dict[str, Any]] = []

        for sess in local_sessions:
            if not isinstance(sess, dict):
                continue
            target_low = " ".join(
                str(sess.get(k) or "")
                for k in ("target_info", "provider", "backend_url", "api_base")
            ).lower()
            s_mod_low = str(sess.get("model") or "").strip().lower()
            is_vllm_sess = (
                f":{vllm_port}" in target_low
                or "vllm" in target_low
                or (valid_vllm_mod and bool(s_mod_low) and (s_mod_low == vllm_mod_low or vllm_mod_low in s_mod_low))
            )
            if is_vllm_sess:
                rc_sessions.append(sess)
            else:
                vk_sessions.append(sess)

        rc_sessions.sort(key=lambda s: float(s.get("updated_at") or 0.0), reverse=True)
        vk_sessions.sort(key=lambda s: float(s.get("updated_at") or 0.0), reverse=True)

        vk_sql_ts = float(vk_sessions[0].get("updated_at") or 0.0) if vk_sessions else 0.0
        top_rc_sess = rc_sessions[0] if rc_sessions else {}
        top_rc_ts = float(top_rc_sess.get("updated_at") or 0.0) if top_rc_sess else 0.0

        ow_info = sqlite_data.get("openwebui") or {}
        ow_ts = float(ow_info.get("latest_ts") or 0.0)
        ow_reqs = ow_info.get("requests") or []
        ow_matches_vllm = any(
            valid_vllm_mod and (vllm_mod_low in str(r.get("model") or "").lower())
            for r in ow_reqs
            if isinstance(r, dict)
        ) or (vllm_online and not vk_online and bool(ow_reqs))

        if ow_ts > 0 and not ow_matches_vllm and vk_online:
            vk_sql_ts = max(vk_sql_ts, ow_ts)

        ow_vllm_ts = (
            ow_ts
            if (ow_matches_vllm or (not top_rc_sess and vllm_online and ow_ts > 0 and (now_ts - ow_ts <= 3600.0)))
            else 0.0
        )
        rc_sql_ts = max(top_rc_ts, ow_vllm_ts)

        if top_rc_sess and top_rc_ts >= ow_vllm_ts and (
            (now_ts - top_rc_ts) <= 86400.0
            or str(top_rc_sess.get("status") or "").upper() in ("ACTIVE", "OPEN")
        ):
            src_low = str(top_rc_sess.get("source") or "").lower()
            if "hermes" in src_low:
                client_name = "Hermes Agent"
                client_key = "hermes"
            else:
                client_name = "OpenCode"
                client_key = "opencode"
            client_port = vllm_port
        elif ow_vllm_ts > 0 and ((now_ts - ow_vllm_ts) <= 3600.0 or ow_matches_vllm):
            client_name = "OpenWebUI"
            client_key = "webui"
            client_port = webui_port
        else:
            client_name = "API Direct"
            client_key = "api_direct"
            client_port = vllm_port

        return {
            "client_name": client_name,
            "client_port": client_port,
            "client_key": client_key,
            "session": top_rc_sess,
            "vk_sql_ts": vk_sql_ts,
            "rc_sql_ts": rc_sql_ts,
        }

    def write_ipc_atomic(self, payload: Dict[str, Any]) -> None:
        """Écrire via fichier temporaire + os.replace vers /tmp/tokenwatcher_widget_state.json."""
        ipc_cfg = self._full_config.get("ipc", DEFAULT_PORTS_CONFIG["ipc"])
        target_path = Path(str(ipc_cfg.get("state_file", "/tmp/tokenwatcher_widget_state.json")))
        tmp_path = target_path.with_suffix(target_path.suffix + ".tmp")

        tmp_path.parent.mkdir(parents=True, exist_ok=True)
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, target_path)

    async def run_forever(self) -> None:
        """Boucle principale selon ipc.polling_interval_sec."""
        self.sysfs_probe.discover_sensors()
        cfg = self.load_ports_config()
        interval = float(cfg.get("ipc", {}).get("polling_interval_sec", 1.0))

        while True:
            t0 = time.monotonic()
            try:
                payload = await self.collect_once()
                self.write_ipc_atomic(payload)
            except Exception as exc:
                print(f"Erreur boucle collecte TokenWatcher: {exc}")
            elapsed = time.monotonic() - t0
            await asyncio.sleep(max(0.1, interval - elapsed))


async def _run_once(daemon: TokenWatcherDaemon) -> None:
    daemon.sysfs_probe.discover_sensors()
    daemon.load_ports_config()
    payload = await daemon.collect_once()
    daemon.write_ipc_atomic(payload)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="TokenWatcher Telemetry Daemon V5.0.1")
    parser.add_argument("--once", action="store_true", help="Exécute un cycle de collecte unique puis quitte.")
    args = parser.parse_args()

    root_dir = Path(__file__).resolve().parent.parent
    daemon = TokenWatcherDaemon(config_dir=root_dir / "config")
    if args.once:
        asyncio.run(_run_once(daemon))
    else:
        asyncio.run(daemon.run_forever())

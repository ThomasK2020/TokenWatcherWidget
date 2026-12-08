"""
Sonde HTTP Multi-Moteurs : Lemonade Vulkan (/slots & /metrics) & vLLM ROCm (/metrics).
Utilise EXCLUSIVEMENT la Stdlib Python (urllib.request dans asyncio.to_thread).
Inspecte /proc/<pid>/cmdline et /proc/<pid>/fdinfo/* lorsque les permissions le permettent.
"""
from __future__ import annotations

import asyncio
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional


class EnginesHttpProbe:
    def __init__(self, ports_config: Dict[str, Any]) -> None:
        self.ports_config = ports_config
        self._last_vulkan_ttft_sec: float = 0.0
        self._last_vulkan_ttft_source: str = "idle"
        self._prev_vulkan_prompt_sec: Optional[float] = None
        self._prev_vulkan_prompt_tok: Optional[float] = None

    def _services(self) -> Dict[str, Any]:
        if "services" in self.ports_config and isinstance(self.ports_config["services"], dict):
            return self.ports_config["services"]
        return self.ports_config

    @staticmethod
    def _http_get_text(url: str, timeout: float = 1.5) -> Optional[str]:
        req = urllib.request.Request(url, headers={"Accept": "application/json, text/plain"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if 200 <= resp.status < 300:
                    return resp.read().decode("utf-8", errors="ignore")
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            return None
        return None

    @classmethod
    def _http_get_json(cls, url: str, timeout: float = 1.5) -> Any:
        raw = cls._http_get_text(url, timeout=timeout)
        if not raw:
            return None
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return None

    @staticmethod
    def _parse_prometheus(text: str) -> Dict[str, float]:
        metrics: Dict[str, float] = {}
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split()
            if len(parts) < 2:
                continue
            key = parts[0].split("{", 1)[0]
            try:
                val = float(parts[-1])
                metrics[key] = metrics.get(key, 0.0) + val
            except ValueError:
                continue
        return metrics

    @staticmethod
    def _find_proc_info(binary_tokens: tuple[str, ...]) -> tuple[Optional[int], List[str]]:
        for pid_dir in Path("/proc").iterdir():
            if not pid_dir.name.isdigit():
                continue
            try:
                raw_cmd = (pid_dir / "cmdline").read_bytes()
            except OSError:
                continue
            if not raw_cmd:
                continue
            args = [a.decode("utf-8", errors="ignore") for a in raw_cmd.split(b"\x00") if a]
            if not args:
                continue
            joined = " ".join(args).lower()
            if any(tok in joined for tok in binary_tokens):
                return int(pid_dir.name), args
        return None, []

    @staticmethod
    def _read_fdinfo_drm_split(pid: Optional[int]) -> Optional[tuple[float, float, float]]:
        if pid is None:
            return None
        fdinfo_dir = Path(f"/proc/{pid}/fdinfo")
        vram_kib = 0
        gtt_kib = 0
        seen_ids: set[str] = set()
        read_any = False
        try:
            entries = list(fdinfo_dir.iterdir())
        except OSError:
            return None
        for fd_file in entries:
            try:
                txt = fd_file.read_text(encoding="utf-8", errors="ignore")
                read_any = True
            except OSError:
                continue
            if "drm-driver:" not in txt:
                continue
            client_id = None
            for line in txt.splitlines():
                if line.startswith("drm-client-id:"):
                    client_id = line.split(":", 1)[1].strip()
                    break
            if client_id and client_id in seen_ids:
                continue
            if client_id:
                seen_ids.add(client_id)
            for line in txt.splitlines():
                m = re.match(r"^drm-memory-(vram|gtt):\s*(\d+)\s*(KiB|MiB|B)?", line.strip())
                if m:
                    kind = m.group(1)
                    val = int(m.group(2))
                    unit = m.group(3) or "B"
                    if unit == "MiB":
                        kib = val * 1024
                    elif unit == "KiB":
                        kib = val
                    else:
                        kib = val // 1024
                    if kind == "vram":
                        vram_kib += kib
                    else:
                        gtt_kib += kib
        total_kib = vram_kib + gtt_kib
        if not read_any or total_kib == 0:
            return None
        total_gb = round(total_kib / (1024 * 1024), 2)
        vram_gb = round(vram_kib / (1024 * 1024), 2)
        gtt_gb = round(gtt_kib / (1024 * 1024), 2)
        return (total_gb, vram_gb, gtt_gb)

    @classmethod
    def _read_fdinfo_drm_gb(cls, pid: Optional[int]) -> Optional[float]:
        split = cls._read_fdinfo_drm_split(pid)
        return split[0] if split is not None else None

    @staticmethod
    def _extract_cli_flags(args: List[str]) -> tuple[List[str], Optional[int], Optional[int]]:
        flags: List[str] = []
        port_found: Optional[int] = None
        ctx_found: Optional[int] = None
        arg_str = " ".join(args)

        m_port = re.search(r"--port\s+(\d+)", arg_str)
        if m_port:
            port_found = int(m_port.group(1))
        m_ctx = re.search(r"(?:--ctx-size|-c)\s+(\d+)", arg_str)
        if m_ctx:
            ctx_found = int(m_ctx.group(1))

        m_ngl = re.search(r"(?:-ngl|--n-gpu-layers)\s+(\d+)", arg_str)
        flags.append(f"NGL {m_ngl.group(1)}" if m_ngl else "NGL 999")

        m_ctk = re.search(r"(?:-ctk|--cache-type-k)\s+(\S+)", arg_str)
        if m_ctk:
            flags.append(f"KV {m_ctk.group(1)}")

        if "-fa on" in arg_str or "--flash-attn" in arg_str:
            flags.append("FA:ON")

        m_reuse = re.search(r"--cache-reuse\s+(\d+)", arg_str)
        if m_reuse:
            flags.append(f"Reuse {m_reuse.group(1)}")

        m_b = re.search(r"(?:^|\s)-b\s+(\d+)", arg_str)
        m_ub = re.search(r"(?:^|\s)-ub\s+(\d+)", arg_str)
        if m_b and m_ub:
            flags.append(f"B {m_b.group(1)}/{m_ub.group(1)}")

        return flags, port_found, ctx_found

    @staticmethod
    def _sanitize_cmdline(args: List[str]) -> str:
        if not args:
            return ""
        cleaned: List[str] = []
        skip_next = False
        secret_flags = {"--api-key", "--hf-token", "--token", "--password"}
        for a in args:
            if skip_next:
                cleaned.append("[REDACTED]")
                skip_next = False
                continue
            al = a.lower()
            if al in secret_flags:
                cleaned.append(a)
                skip_next = True
                continue
            if any(al.startswith(sf + "=") for sf in secret_flags):
                cleaned.append(a.split("=", 1)[0] + "=[REDACTED]")
                continue
            cleaned.append(a)
        return " ".join(cleaned)

    @classmethod
    def _extract_cli_details(cls, args: List[str]) -> Dict[str, Any]:
        arg_str = " ".join(args)
        out: Dict[str, Any] = {
            "model_path": "",
            "ngl": None,
            "kv_type_k": "",
            "kv_type_v": "",
            "flash_attn": False,
            "cache_reuse": None,
            "batch": None,
            "ubatch": None,
            "parallel": None,
            "threads": None,
            "mlock": "--mlock" in arg_str,
            "no_mmap": "--no-mmap" in arg_str,
            "cmdline": cls._sanitize_cmdline(args),
        }
        m_mod = re.search(r"(?:^|\s)(?:-m|--model)\s+(\S+)", arg_str)
        if m_mod:
            out["model_path"] = m_mod.group(1)
        m_ngl = re.search(r"(?:-ngl|--n-gpu-layers)\s+(\d+)", arg_str)
        if m_ngl:
            out["ngl"] = int(m_ngl.group(1))
        m_ctk = re.search(r"(?:-ctk|--cache-type-k)\s+(\S+)", arg_str)
        if m_ctk:
            out["kv_type_k"] = m_ctk.group(1)
        m_ctv = re.search(r"(?:-ctv|--cache-type-v)\s+(\S+)", arg_str)
        if m_ctv:
            out["kv_type_v"] = m_ctv.group(1)
        if "-fa on" in arg_str or "--flash-attn" in arg_str or re.search(r"(?:^|\s)-fa(?:\s|$)", arg_str):
            out["flash_attn"] = True
        m_reuse = re.search(r"--cache-reuse\s+(\d+)", arg_str)
        if m_reuse:
            out["cache_reuse"] = int(m_reuse.group(1))
        m_b = re.search(r"(?:^|\s)(?:-b|--batch-size)\s+(\d+)", arg_str)
        if m_b:
            out["batch"] = int(m_b.group(1))
        m_ub = re.search(r"(?:^|\s)(?:-ub|--ubatch-size)\s+(\d+)", arg_str)
        if m_ub:
            out["ubatch"] = int(m_ub.group(1))
        m_par = re.search(r"(?:^|\s)(?:-np|--parallel)\s+(\d+)", arg_str)
        if m_par:
            out["parallel"] = int(m_par.group(1))
        m_thr = re.search(r"(?:^|\s)(?:-t|--threads)\s+(\d+)", arg_str)
        if m_thr:
            out["threads"] = int(m_thr.group(1))
        return out

    async def poll_vulkan_slots(self) -> Dict[str, Any]:
        """Interroger Lemonade /api/v1/health puis GET /slots & /metrics sur le port Vulkan."""
        services = self._services()
        v_cfg = services.get("vulkan", {})
        admin_cfg = services.get("lemonade_admin", {})
        proxy_cfg = services.get("proxy", {})

        v_host = v_cfg.get("host", "127.0.0.1")
        v_port = int(v_cfg.get("port", 8001))
        slots_ep = v_cfg.get("slots_endpoint", "/slots")
        metrics_ep = v_cfg.get("metrics_endpoint", "/metrics")

        admin_host = admin_cfg.get("host", "127.0.0.1")
        admin_port = int(admin_cfg.get("port", 13305))
        health_ep = admin_cfg.get("health_endpoint", "/api/v1/health")
        models_ep = admin_cfg.get("models_endpoint", "/api/v1/models")
        proxy_port = int(proxy_cfg.get("port", 13306))

        health_url = f"http://{admin_host}:{admin_port}{health_ep}"
        admin_models_url = f"http://{admin_host}:{admin_port}{models_ep}"
        health_data, admin_models_data = await asyncio.gather(
            asyncio.to_thread(self._http_get_json, health_url, 1.0),
            asyncio.to_thread(self._http_get_json, admin_models_url, 1.0),
        )
        catalog_sizes: Dict[str, float] = {}
        if isinstance(admin_models_data, dict):
            for cm in admin_models_data.get("data") or []:
                if not isinstance(cm, dict):
                    continue
                sz = cm.get("size")
                if not isinstance(sz, (int, float)) or float(sz) <= 0:
                    continue
                sz_f = float(sz)
                if cm.get("id"):
                    catalog_sizes[str(cm["id"])] = sz_f
                if cm.get("checkpoint"):
                    catalog_sizes[str(cm["checkpoint"])] = sz_f

        pid, cmd_args = await asyncio.to_thread(self._find_proc_info, ("llama-server",))
        model_name = "Aucun modèle chargé"
        quant_str = ""
        ckpt_str = ""
        recipe_opts: Dict[str, Any] = {}
        launch_args: List[str] = list(cmd_args)
        ctx_from_health: Optional[int] = None

        if isinstance(health_data, dict):
            loaded_list = health_data.get("all_models_loaded") or []
            if loaded_list and isinstance(loaded_list[0], dict):
                m_info = loaded_list[0]
                model_name = m_info.get("model_name") or health_data.get("model_loaded") or model_name
                if pid is None and isinstance(m_info.get("pid"), int):
                    pid = m_info["pid"]
                if not launch_args and isinstance(m_info.get("launch_command"), list):
                    launch_args = [str(x) for x in m_info["launch_command"]]
                backend_url = m_info.get("backend_url")
                if isinstance(backend_url, str):
                    parsed_u = urllib.parse.urlparse(backend_url)
                    if parsed_u.port:
                        v_port = parsed_u.port
                    if parsed_u.hostname:
                        v_host = parsed_u.hostname
                ckpt_str = str(m_info.get("checkpoint") or "")
                m_q = re.search(r"(Q\d+_[A-Z0-9_]+|IQ\d+_[A-Z0-9_]+)", ckpt_str)
                if m_q:
                    quant_str = m_q.group(1)
                ro = m_info.get("recipe_options") or {}
                if isinstance(ro, dict):
                    recipe_opts = dict(ro)
                    if ro.get("ctx_size"):
                        ctx_from_health = int(ro["ctx_size"])
            elif health_data.get("model_loaded"):
                model_name = str(health_data["model_loaded"])

        flags, cmd_port, cmd_ctx = self._extract_cli_flags(launch_args)
        cli_det = self._extract_cli_details(launch_args)
        if cmd_port and not isinstance(health_data, dict):
            v_port = cmd_port

        slots_url = f"http://{v_host}:{v_port}{slots_ep}"
        metrics_url = f"http://{v_host}:{v_port}{metrics_ep}"
        props_url = f"http://{v_host}:{v_port}/props"
        slots_data, metrics_raw, props_data, fdinfo_split = await asyncio.gather(
            asyncio.to_thread(self._http_get_json, slots_url, 1.5),
            asyncio.to_thread(self._http_get_text, metrics_url, 1.5),
            asyncio.to_thread(self._http_get_json, props_url, 1.0),
            asyncio.to_thread(self._read_fdinfo_drm_split, pid),
        )
        fdinfo_gb = fdinfo_split[0] if fdinfo_split is not None else None
        fdinfo_vram_gb = fdinfo_split[1] if fdinfo_split is not None else None
        fdinfo_gtt_gb = fdinfo_split[2] if fdinfo_split is not None else None

        prom = self._parse_prometheus(metrics_raw) if metrics_raw else {}
        online = slots_data is not None or bool(prom)

        n_ctx = ctx_from_health or cmd_ctx or 65536
        kv_used = 0
        kv_cached = 0
        is_processing = False
        tg_tps = 0.0
        pp_tps = 0.0
        ttft_sec = 0.0
        temp_param: Optional[float] = None
        rep_pen: Optional[float] = None
        sampling_cfg: Dict[str, Any] = {}
        raw_props = props_data if isinstance(props_data, dict) else {}
        raw_def_gen = raw_props.get("default_generation_settings")
        raw_def_params = raw_def_gen.get("params") if isinstance(raw_def_gen, dict) else None
        def_gen_params: Dict[str, Any] = raw_def_params if isinstance(raw_def_params, dict) else {}
        for sp_key in ("temperature", "top_p", "top_k", "min_p", "repeat_penalty", "n_predict", "seed"):
            if sp_key in def_gen_params and def_gen_params[sp_key] is not None:
                sampling_cfg[sp_key] = def_gen_params[sp_key]
        if raw_props.get("model_path") and not cli_det.get("model_path"):
            cli_det["model_path"] = str(raw_props["model_path"])

        if isinstance(slots_data, list) and slots_data and isinstance(slots_data[0], dict):
            slot0 = slots_data[0]
            n_ctx = int(slot0.get("n_ctx") or n_ctx)
            is_processing = any(bool(s.get("is_processing", False)) for s in slots_data if isinstance(s, dict))
            # Trouver le slot actif (ou slot0 par défaut) pour les métriques héro
            active_slot = next((s for s in slots_data if isinstance(s, dict) and s.get("is_processing")), slot0)
            n_past = int(active_slot.get("n_past") or active_slot.get("n_prompt_tokens") or 0)
            n_decoded = 0
            nxt = active_slot.get("next_token")
            if isinstance(nxt, list) and nxt and isinstance(nxt[0], dict):
                n_decoded = int(nxt[0].get("n_decoded") or 0)
            kv_used = n_past + n_decoded
            kv_cached = int(active_slot.get("n_prompt_tokens_cache") or 0)
            timings = active_slot.get("timings")
            if isinstance(timings, dict):
                tg_tps = float(timings.get("predicted_per_second") or 0.0)
                pp_tps = float(timings.get("prompt_per_second") or 0.0)
                if timings.get("prompt_ms"):
                    ttft_sec = float(timings["prompt_ms"]) / 1000.0
                if timings.get("cache_n"):
                    kv_cached = int(timings["cache_n"])
            params = active_slot.get("params")
            if isinstance(params, dict):
                for sp_key in ("temperature", "top_p", "top_k", "min_p", "repeat_penalty", "n_predict", "seed"):
                    if sp_key in params and params[sp_key] is not None:
                        sampling_cfg[sp_key] = params[sp_key]
                if isinstance(params.get("temperature"), (int, float)):
                    temp_param = round(float(params["temperature"]), 2)
                if isinstance(params.get("repeat_penalty"), (int, float)):
                    rep_pen = round(float(params["repeat_penalty"]), 2)
        if temp_param is None and isinstance(sampling_cfg.get("temperature"), (int, float)):
            temp_param = round(float(sampling_cfg["temperature"]), 2)
        if rep_pen is None and isinstance(sampling_cfg.get("repeat_penalty"), (int, float)):
            rep_pen = round(float(sampling_cfg["repeat_penalty"]), 2)

        parsed_slots: List[Dict[str, Any]] = []
        if isinstance(slots_data, list):
            for s in slots_data:
                if not isinstance(s, dict):
                    continue
                s_ctx = int(s.get("n_ctx") or n_ctx or 65536)
                s_past = int(s.get("n_past") or s.get("n_prompt_tokens") or 0)
                s_dec = 0
                s_nxt = s.get("next_token")
                if isinstance(s_nxt, list) and s_nxt and isinstance(s_nxt[0], dict):
                    s_dec = int(s_nxt[0].get("n_decoded") or 0)
                s_used = s_past + s_dec
                raw_tim = s.get("timings")
                s_tim: Dict[str, Any] = raw_tim if isinstance(raw_tim, dict) else {}
                parsed_slots.append({
                    "id": int(s.get("id", len(parsed_slots))),
                    "id_task": s.get("id_task"),
                    "is_processing": bool(s.get("is_processing", False)),
                    "n_ctx": s_ctx,
                    "kv_used": s_used,
                    "kv_pct": min(100, round((s_used / max(1, s_ctx)) * 100)),
                    "tg_tps": round(float(s_tim.get("predicted_per_second") or 0.0), 1),
                })

        # Fallback métriques moyennes Prometheus quand le slot est IDLE
        if tg_tps <= 0.0:
            if prom.get("llamacpp:predicted_tokens_seconds", 0.0) > 0:
                tg_tps = prom["llamacpp:predicted_tokens_seconds"]
            elif prom.get("llamacpp:tokens_predicted_seconds_total", 0.0) > 0:
                tg_tps = prom.get("llamacpp:tokens_predicted_total", 0.0) / prom["llamacpp:tokens_predicted_seconds_total"]
        if pp_tps <= 0.0:
            if prom.get("llamacpp:prompt_tokens_seconds", 0.0) > 0:
                pp_tps = prom["llamacpp:prompt_tokens_seconds"]
            elif prom.get("llamacpp:prompt_seconds_total", 0.0) > 0:
                pp_tps = prom.get("llamacpp:prompt_tokens_total", 0.0) / prom["llamacpp:prompt_seconds_total"]
        if kv_used == 0 and prom.get("llamacpp:n_tokens_max"):
            kv_used = int(prom["llamacpp:n_tokens_max"])

        local_gen_tok = int(prom.get("llamacpp:tokens_predicted_total", 0))
        local_prompt_tok = int(prom.get("llamacpp:prompt_tokens_total", 0))
        local_cached_tok = int(prom.get("llamacpp:prompt_tokens_cached_total", 0))
        local_served_tok = local_gen_tok + local_prompt_tok + local_cached_tok

        p_sec_tot = float(prom.get("llamacpp:prompt_seconds_total", 0.0))
        p_tok_tot = float(prom.get("llamacpp:prompt_tokens_total", 0.0))
        if ttft_sec > 0.0:
            self._last_vulkan_ttft_sec = ttft_sec
            self._last_vulkan_ttft_source = "live"
            ttft_source = "live"
        else:
            if self._prev_vulkan_prompt_sec is not None and p_sec_tot > self._prev_vulkan_prompt_sec:
                delta_sec = round(p_sec_tot - self._prev_vulkan_prompt_sec, 3)
                if delta_sec > 0.0:
                    self._last_vulkan_ttft_sec = delta_sec
                    self._last_vulkan_ttft_source = "last_run"
            if self._last_vulkan_ttft_sec > 0.0:
                ttft_sec = self._last_vulkan_ttft_sec
                ttft_source = self._last_vulkan_ttft_source
            elif pp_tps > 0.0 and p_sec_tot > 0.0:
                ttft_sec = round(min(max(1, kv_used or 512), 512) / pp_tps, 2)
                ttft_source = "est"
            else:
                ttft_source = "idle"
        self._prev_vulkan_prompt_sec = p_sec_tot
        self._prev_vulkan_prompt_tok = p_tok_tot

        kv_pct = min(100, round((kv_used / n_ctx) * 100)) if n_ctx > 0 else 0
        ctx_label = f"{round(n_ctx / 1024)}k" if n_ctx >= 1024 else str(n_ctx)

        active_slots_cnt = sum(1 for s in parsed_slots if s["is_processing"])
        total_slots_cnt = len(parsed_slots)
        if not online:
            status_label = "OFFLINE"
        elif total_slots_cnt > 1:
            run_tag = "RUN" if (is_processing or prom.get("llamacpp:requests_processing", 0) > 0) else "IDLE"
            status_label = f"SLOTS ({active_slots_cnt}/{total_slots_cnt}) · {run_tag}"
        elif is_processing or prom.get("llamacpp:requests_processing", 0) > 0:
            status_label = "SLOT 0 · RUN"
        else:
            status_label = "SLOT 0 · IDLE"

        tuning_badges: List[str] = []
        if temp_param is not None:
            tuning_badges.append(f"Temp {temp_param}")
        if rep_pen is not None:
            tuning_badges.append(f"RepPen {rep_pen}")
        tuning_badges.extend(flags)
        tuning_badges.append("stream_options: include_usage")

        extra_lemonade = []
        if isinstance(health_data, dict):
            loaded_list = health_data.get("all_models_loaded") or []
            for idx, m_extra in enumerate(loaded_list[1:], 1):
                if not isinstance(m_extra, dict):
                    continue
                b_url = str(m_extra.get("backend_url") or "")
                parsed_b = urllib.parse.urlparse(b_url)
                e_host = parsed_b.hostname or v_host
                e_port = parsed_b.port or (v_port + idx)
                e_slots_url = f"http://{e_host}:{e_port}{slots_ep}"
                e_slots = await asyncio.to_thread(self._http_get_json, e_slots_url, 0.8)
                e_ctx = int((m_extra.get("recipe_options") or {}).get("ctx_size") or 32768)
                e_used = 0
                e_tps = 0.0
                e_active_slots = False
                if isinstance(e_slots, list) and e_slots and isinstance(e_slots[0], dict):
                    es0 = e_slots[0]
                    e_ctx = int(es0.get("n_ctx") or e_ctx)
                    e_used = int(es0.get("n_past") or es0.get("n_prompt_tokens") or 0)
                    e_active_slots = any(bool(s.get("is_processing")) for s in e_slots if isinstance(s, dict))
                    raw_et = es0.get("timings")
                    et: Dict[str, Any] = raw_et if isinstance(raw_et, dict) else {}
                    e_tps = round(float(et.get("predicted_per_second") or 0.0), 1)
                e_pid = m_extra.get("pid") if isinstance(m_extra.get("pid"), int) else None
                e_gb = await asyncio.to_thread(self._read_fdinfo_drm_gb, e_pid)
                e_dev = str(m_extra.get("device") or "gpu").upper()
                e_recipe = str(m_extra.get("recipe") or "llamacpp").strip().lower()
                e_type = str(m_extra.get("type") or "").strip().lower()
                e_model_name = str(m_extra.get("model_name") or f"Model :{e_port}")
                e_ckpt = str(m_extra.get("checkpoint") or "")
                e_est_size = round(float(catalog_sizes.get(e_model_name) or catalog_sizes.get(e_ckpt) or 0.0), 1)
                e_is_busy = bool(m_extra.get("is_busy", False) or m_extra.get("is_streaming", False) or e_active_slots)
                e_uma_source = "fdinfo" if e_gb is not None else ("catalog_est" if e_est_size > 0 else "unknown")
                extra_lemonade.append({
                    "id": f"lemonade-{idx}-{e_port}",
                    "online": bool(m_extra.get("backend_alive", True)),
                    "is_busy": e_is_busy,
                    "status": "RUN" if e_is_busy else "IDLE",
                    "engine": "LEMONADE",
                    "recipe": e_recipe,
                    "model_type": e_type,
                    "badge": f"[LEMONADE · {e_dev}]",
                    "model": e_model_name,
                    "host": f"http://{e_host}",
                    "port": e_port,
                    "speed_tps": e_tps,
                    "uma_alloc_gb": round(float(e_gb), 1) if e_gb is not None else 0.0,
                    "uma_source": e_uma_source,
                    "est_size_gb": e_est_size,
                    "uma_estimated": False,
                    "kv_used_tokens": e_used,
                    "kv_max_tokens": e_ctx,
                    "kv_pct": min(100, round((e_used / max(1, e_ctx)) * 100)),
                    "flags": [f"Device {e_dev}", e_recipe] + ([e_type] if e_type else []),
                    "client_name": "Lemonade",
                })

        primary_est_size = round(float(catalog_sizes.get(model_name) or catalog_sizes.get(ckpt_str) or 0.0), 1)
        return {
            "online": online,
            "badge": "[VULKAN]",
            "model": model_name,
            "quant": quant_str,
            "host": f"http://{v_host}",
            "port": v_port,
            "status_label": status_label,
            "slots": parsed_slots,
            "slots_active": active_slots_cnt,
            "slots_total": total_slots_cnt,
            "extra_lemonade": extra_lemonade,
            "primary_est_size_gb": primary_est_size,
            "speed_tps": round(tg_tps, 1),
            "speed_pp_tps": round(pp_tps),
            "ttft_sec": round(ttft_sec, 2),
            "ttft_source": ttft_source,
            "uma_alloc_gb": fdinfo_gb,
            "vram_gb": fdinfo_vram_gb,
            "gtt_gb": fdinfo_gtt_gb,
            "kv_alloc_gb": round((kv_used / max(1, n_ctx)) * 2.0, 2) if online else 0.0,
            "ctx_label": ctx_label,
            "kv_used_tokens": kv_used,
            "kv_max_tokens": n_ctx,
            "kv_cached_tokens": kv_cached or local_cached_tok,
            "kv_pct": kv_pct,
            "flags": flags,
            "tuning_badges": tuning_badges,
            "client_name": "OpenCode",
            "proxy_name": "Proxy",
            "proxy_port": proxy_port,
            "local_generated_tokens": local_gen_tok,
            "local_prompt_tokens": local_prompt_tok,
            "local_cached_tokens": local_cached_tok,
            "local_served_tokens": local_served_tok,
            "model_config": {
                "online": online,
                "engine": "Vulkan (llama-server)",
                "model": model_name,
                "checkpoint": ckpt_str or cli_det.get("model_path") or "--",
                "quant": quant_str or "GGUF",
                "pid": pid,
                "port": v_port,
                "uma_gb": fdinfo_gb,
                "ctx_size": n_ctx,
                "parallel_slots": total_slots_cnt or cli_det.get("parallel") or 1,
                "ngl": cli_det.get("ngl") if cli_det.get("ngl") is not None else "999",
                "flash_attn": bool(cli_det.get("flash_attn", False)),
                "kv_cache": (
                    f"{cli_det['kv_type_k']}/{cli_det['kv_type_v'] or cli_det['kv_type_k']}"
                    if cli_det.get("kv_type_k")
                    else "default"
                ),
                "cache_reuse": cli_det.get("cache_reuse"),
                "batch": f"{cli_det['batch']}/{cli_det['ubatch']}" if cli_det.get("batch") and cli_det.get("ubatch") else "--",
                "threads": cli_det.get("threads"),
                "recipe_options": recipe_opts,
                "sampling": sampling_cfg,
                "cmdline": cli_det.get("cmdline") or "",
            },
        }

    async def poll_vllm_metrics(self) -> Dict[str, Any]:
        """Interroger GET /metrics (Prometheus) sur le port vLLM configuré."""
        services = self._services()
        r_cfg = services.get("vllm_rocm", {})
        w_cfg = services.get("open_webui", {})

        r_host = r_cfg.get("host", "127.0.0.1")
        r_port = int(r_cfg.get("port", 8000))
        metrics_ep = r_cfg.get("metrics_endpoint", "/metrics")
        models_ep = r_cfg.get("models_endpoint", "/v1/models")
        webui_port = int(w_cfg.get("port", 8080))

        metrics_url = f"http://{r_host}:{r_port}{metrics_ep}"
        models_url = f"http://{r_host}:{r_port}{models_ep}"
        pid, cmd_args = await asyncio.to_thread(self._find_proc_info, ("vllm.entrypoints", "vllm serve"))

        metrics_raw, models_data, fdinfo_split = await asyncio.gather(
            asyncio.to_thread(self._http_get_text, metrics_url, 1.5),
            asyncio.to_thread(self._http_get_json, models_url, 1.0),
            asyncio.to_thread(self._read_fdinfo_drm_split, pid),
        )
        fdinfo_gb = fdinfo_split[0] if fdinfo_split is not None else None
        fdinfo_vram_gb = fdinfo_split[1] if fdinfo_split is not None else None
        fdinfo_gtt_gb = fdinfo_split[2] if fdinfo_split is not None else None

        model_name = "vLLM ROCm (Inactif)"
        if isinstance(models_data, dict):
            d_list = models_data.get("data") or []
            if d_list and isinstance(d_list[0], dict) and d_list[0].get("id"):
                model_name = str(d_list[0]["id"])

        if not metrics_raw:
            return {
                "online": False,
                "badge": "[ROCm 7.x]",
                "model": model_name,
                "host": f"http://{r_host}",
                "port": r_port,
                "running_reqs": 0,
                "waiting_reqs": 0,
                "speed_tps": 0.0,
                "gtt_pool_gb": fdinfo_gb or 0.0,
                "vram_gb": fdinfo_vram_gb or 0.0,
                "gtt_gb": fdinfo_gtt_gb or 0.0,
                "gtt_pool_pct": 0.0,
                "gtt_active_gb": 0.0,
                "paged_cache_pct": 0,
                "prefix_cache_hit_pct": 0,
                "preemptions": 0,
                "avg_ttft_sec": 0.0,
                "flags": ["/dev/kfd", "Continuous Batching"],
                "client_name": "OpenWebUI",
                "client_port": webui_port,
                "vllm_requests": [],
                "model_config": {
                    "online": False,
                    "engine": "ROCm 7.x (vLLM)",
                    "model": model_name,
                    "checkpoint": model_name,
                    "quant": "AWQ/FP16",
                    "pid": pid,
                    "port": r_port,
                    "uma_gb": fdinfo_gb,
                    "ctx_size": 0,
                    "parallel_slots": 0,
                    "ngl": "ALL",
                    "flash_attn": True,
                    "kv_cache": "PagedAttention",
                    "cache_reuse": "APC" if "--enable-prefix-caching" in " ".join(cmd_args) else None,
                    "batch": "--",
                    "threads": None,
                    "recipe_options": {},
                    "sampling": {},
                    "cmdline": self._sanitize_cmdline(cmd_args),
                },
            }

        prom = self._parse_prometheus(metrics_raw)
        running = int(prom.get("vllm:num_requests_running", 0))
        waiting = int(prom.get("vllm:num_requests_waiting", 0))
        kv_factor = prom.get("vllm:gpu_cache_usage_factor", 0.0)
        paged_pct = min(100, max(0, round(kv_factor * 100)))

        hit_queries = prom.get("vllm:gpu_prefix_cache_hit_rate", 0.0)
        if hit_queries == 0.0 and prom.get("vllm:prefix_cache_queries_total", 0.0) > 0:
            hit_queries = prom.get("vllm:prefix_cache_hits_total", 0.0) / prom["vllm:prefix_cache_queries_total"]
        prefix_hit_pct = min(100, max(0, round(hit_queries * 100)))
        preemptions = int(prom.get("vllm:num_preemptions_total", 0))

        ttft_sum = prom.get("vllm:time_to_first_token_seconds_sum", 0.0)
        ttft_cnt = prom.get("vllm:time_to_first_token_seconds_count", 0.0)
        avg_ttft = round(ttft_sum / ttft_cnt, 2) if ttft_cnt > 0 else 0.0

        gen_sum = prom.get("vllm:generation_tokens_total", 0.0)
        e2e_sum = prom.get("vllm:e2e_request_latency_seconds_sum", 0.0)
        speed_tps = round(gen_sum / e2e_sum, 1) if e2e_sum > 0 else 0.0

        pool_gb = fdinfo_gb or 0.0
        active_gb = round(pool_gb * (paged_pct / 100.0), 1)

        return {
            "online": True,
            "badge": "[ROCm 7.x]",
            "model": model_name,
            "host": f"http://{r_host}",
            "port": r_port,
            "running_reqs": running,
            "waiting_reqs": waiting,
            "speed_tps": speed_tps,
            "gtt_pool_gb": round(pool_gb, 1),
            "vram_gb": round(fdinfo_vram_gb, 1) if fdinfo_vram_gb is not None else None,
            "gtt_gb": round(fdinfo_gtt_gb, 1) if fdinfo_gtt_gb is not None else None,
            "gtt_pool_pct": 0.0,
            "gtt_active_gb": active_gb,
            "paged_cache_pct": paged_pct,
            "prefix_cache_hit_pct": prefix_hit_pct,
            "preemptions": preemptions,
            "avg_ttft_sec": avg_ttft,
            "flags": ["/dev/kfd", "Continuous Batching"],
            "client_name": "OpenWebUI",
            "client_port": webui_port,
            "vllm_requests": [],
            "model_config": {
                "online": True,
                "engine": "ROCm 7.x (vLLM)",
                "model": model_name,
                "checkpoint": model_name,
                "quant": "AWQ/FP16",
                "pid": pid,
                "port": r_port,
                "uma_gb": round(pool_gb, 1),
                "ctx_size": 0,
                "parallel_slots": running,
                "ngl": "ALL",
                "flash_attn": True,
                "kv_cache": "PagedAttention",
                "cache_reuse": "APC" if "--enable-prefix-caching" in " ".join(cmd_args) else None,
                "batch": "Continuous",
                "threads": None,
                "recipe_options": {},
                "sampling": {},
                "cmdline": self._sanitize_cmdline(cmd_args),
            },
        }

    async def poll_ollama_models(self) -> List[Dict[str, Any]]:
        """Interroger GET /api/ps d'Ollama pour découvrir les modèles chargés en parallèle."""
        services = self._services()
        o_cfg = services.get("ollama", {})
        o_host = o_cfg.get("host", "127.0.0.1")
        o_port = int(o_cfg.get("port", 11434))
        ps_ep = o_cfg.get("ps_endpoint", "/api/ps")
        ps_url = f"http://{o_host}:{o_port}{ps_ep}"

        data = await asyncio.to_thread(self._http_get_json, ps_url, 0.8)
        if not isinstance(data, dict):
            return []
        models = data.get("models") or []
        instances: List[Dict[str, Any]] = []
        for idx, m in enumerate(models):
            if not isinstance(m, dict):
                continue
            name = str(m.get("name") or m.get("model") or f"ollama-{idx}")
            size_vram = float(m.get("size_vram") or m.get("size") or 0.0)
            ctx_len = int(m.get("context_length") or 32768)
            raw_details = m.get("details")
            details: Dict[str, Any] = raw_details if isinstance(raw_details, dict) else {}
            flags = [
                str(details.get("format") or "gguf").upper(),
                str(details.get("parameter_size") or ""),
                str(details.get("quantization_level") or ""),
            ]
            size_gb = round(size_vram / (1024 ** 3), 1)
            instances.append({
                "id": f"ollama-{idx}-{o_port}",
                "online": True,
                "is_busy": False,
                "status": "IDLE",
                "engine": "OLLAMA",
                "recipe": str(details.get("format") or "gguf").lower(),
                "model_type": "llm",
                "badge": "[OLLAMA]",
                "model": name,
                "host": f"http://{o_host}",
                "port": o_port,
                "speed_tps": 0.0,
                "uma_alloc_gb": size_gb,
                "uma_source": "ollama_ps",
                "est_size_gb": size_gb,
                "uma_estimated": False,
                "kv_used_tokens": 0,
                "kv_max_tokens": ctx_len,
                "kv_pct": 0,
                "flags": [f for f in flags if f],
                "client_name": "Ollama API",
            })
        return instances

"""
Sonde HTTP Multi-Moteurs : Lemonade Vulkan (/slots & /metrics) & vLLM ROCm (/metrics).
Utilise EXCLUSIVEMENT la Stdlib Python (urllib.request dans asyncio.to_thread).
Inspecte /proc/<pid>/cmdline et /proc/<pid>/fdinfo/* lorsque les permissions le permettent.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import time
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
        # État monotone vLLM (V0 + V1) pour calcul tok/s temps réel (TG & PP)
        self._prev_vllm_gen_tok: Optional[int] = None
        self._prev_vllm_ts: Optional[float] = None
        self._prev_vllm_itl_sum: float = 0.0
        self._prev_vllm_itl_cnt: float = 0.0
        self._prev_vllm_prefill_tok: float = 0.0
        self._prev_vllm_ttft_sum: float = 0.0
        self._prev_vllm_ttft_cnt: float = 0.0
        self._last_vllm_tps: float = 0.0
        self._last_vllm_pp_tps: int = 0
        # Cache non-bloquant ComfyUI (:8188) : TTL 15s sur /system_stats et transition sur /history
        self._comfy_stats_cache: Optional[Dict[str, Any]] = None
        self._comfy_stats_ts: float = 0.0
        self._comfy_last_workflow: Dict[str, Any] = {}
        self._comfy_last_queue_sig: Optional[tuple[int, int, str]] = None
        self._comfy_seen_prompts: set[str] = set()
        self._comfy_completed_reqs: int = 0
        self._comfy_history_primed: bool = False
        self._comfy_last_busy_ts: Optional[float] = None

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
    def _parse_lemonade_prometheus(text: Optional[str]) -> Dict[str, Any]:
        """Extrait les compteurs par modèle et les plafonds de pools depuis :13305/metrics."""
        by_model: Dict[str, Dict[str, Any]] = {}
        pool_limits: Dict[str, int] = {}
        if not text:
            return {"by_model": by_model, "pool_limits": pool_limits}

        line_re = re.compile(
            r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{([^}]*)\})?\s+([-+]?[0-9]*\.?[0-9]+(?:[eE][-+]?[0-9]+)?)$"
        )
        label_re = re.compile(r'([a-zA-Z_][a-zA-Z0-9_]*)="((?:\\.|[^"\\])*)"')

        field_map = {
            "lemonade_model_requests_total": ("requests_total", int),
            "lemonade_model_input_tokens_total": ("input_tokens_total", int),
            "lemonade_model_output_tokens_total": ("output_tokens_total", int),
            "lemonade_model_prompt_tokens_total": ("prompt_tokens_total", int),
            "lemonade_model_cache_tokens_total": ("cache_tokens_total", int),
            "lemonade_model_input_tokens": ("last_input_tokens", int),
            "lemonade_model_output_tokens": ("last_output_tokens", int),
            "lemonade_model_tokens_per_second": ("tokens_per_second", float),
            "lemonade_model_time_to_first_token_seconds": ("ttft_seconds", float),
        }

        for raw_line in text.splitlines():
            s = raw_line.strip()
            if not s or s.startswith("#"):
                continue
            m = line_re.match(s)
            if not m:
                continue
            metric_name, labels_blob, val_str = m.group(1), m.group(2) or "", m.group(3)
            try:
                fval = float(val_str)
            except ValueError:
                continue
            labels = {k: v for k, v in label_re.findall(labels_blob)}
            if metric_name == "lemonade_max_loaded_models" and labels.get("type"):
                pool_limits[labels["type"].strip().lower()] = int(round(fval))
                continue
            target = field_map.get(metric_name)
            if not target:
                continue
            m_name = labels.get("model_name") or labels.get("checkpoint")
            if not m_name:
                continue
            field_key, caster = target
            rec = by_model.setdefault(
                m_name,
                {
                    "requests_total": 0,
                    "input_tokens_total": 0,
                    "output_tokens_total": 0,
                    "prompt_tokens_total": 0,
                    "cache_tokens_total": 0,
                    "last_input_tokens": 0,
                    "last_output_tokens": 0,
                    "tokens_per_second": 0.0,
                    "ttft_seconds": 0.0,
                },
            )
            rec[field_key] = int(round(fval)) if caster is int else round(fval, 3)

        return {"by_model": by_model, "pool_limits": pool_limits}

    @staticmethod
    def _is_primary_llm_candidate(m_entry: Dict[str, Any]) -> bool:
        """Retourne True uniquement pour un moteur conversationnel LLM/VLM destiné à #section-hero."""
        m_type = str(m_entry.get("type") or "").strip().lower()
        m_recipe = str(m_entry.get("recipe") or "").strip().lower()
        raw_cmd = m_entry.get("launch_command")
        cmd_tokens = [str(x).strip().lower() for x in raw_cmd] if isinstance(raw_cmd, list) else []
        non_chat_flags = {"--embedding", "--embeddings", "--reranking", "--rerank"}
        if any(tok in non_chat_flags for tok in cmd_tokens):
            return False
        if m_type:
            return m_type in ("llm", "vlm", "chat")
        return m_recipe in ("llamacpp", "vllm", "flm", "")

    @staticmethod
    def _compute_idle_seconds(last_use: Any, is_busy: bool) -> Optional[int]:
        """Calcule la durée d'inactivité (secondes) depuis last_use (steady_clock ms Lemonade ou epoch)."""
        if is_busy:
            return 0
        if not isinstance(last_use, (int, float)) or float(last_use) <= 0:
            return None
        lu = float(last_use)
        now_mono_ms = time.monotonic() * 1000.0
        now_epoch_s = time.time()
        if lu > 1_000_000_000_000.0:
            return max(0, int(round((now_epoch_s * 1000.0 - lu) / 1000.0)))
        if lu <= now_mono_ms + 5000.0:
            return max(0, int(round((now_mono_ms - lu) / 1000.0)))
        if 1_600_000_000.0 <= lu <= now_epoch_s + 60.0:
            return max(0, int(round(now_epoch_s - lu)))
        return None

    @staticmethod
    def _read_proc_cmdline(pid: Optional[int]) -> List[str]:
        if pid is None or not Path("/proc").exists():
            return []
        try:
            raw = Path(f"/proc/{pid}/cmdline").read_bytes()
        except OSError:
            return []
        return [a.decode("utf-8", errors="ignore") for a in raw.split(b"\x00") if a]

    @staticmethod
    def _read_proc_uptime_sec(pid: Optional[int]) -> Optional[int]:
        """Âge du processus en secondes via /proc/<pid>/stat et /proc/uptime (zéro subprocess)."""
        if pid is None or not Path("/proc").exists() or not hasattr(os, "sysconf"):
            return None
        try:
            up_txt = Path("/proc/uptime").read_text(encoding="utf-8", errors="ignore").split()[0]
            sys_uptime = float(up_txt)
            stat_txt = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="ignore")
            rparen = stat_txt.rfind(")")
            if rparen < 0:
                return None
            after = stat_txt[rparen + 2 :].split()
            start_ticks = float(after[19])
            clk_tck = float(os.sysconf("SC_CLK_TCK"))
            if clk_tck <= 0:
                return None
            return max(0, int(round(sys_uptime - (start_ticks / clk_tck))))
        except (OSError, ValueError, IndexError):
            return None

    @classmethod
    def _extract_multimodal_details(
        cls, m_extra: Dict[str, Any], pid: Optional[int] = None
    ) -> Dict[str, Any]:
        """
        Extraction dynamique Zero-Hardcode du pipeline, des artefacts sous-modèles
        et des paramètres opérationnels depuis recipe_options + launch_command.
        """
        ro_raw = m_extra.get("recipe_options")
        ro: Dict[str, Any] = dict(ro_raw) if isinstance(ro_raw, dict) else {}
        m_type = str(m_extra.get("type") or "").strip().lower()

        raw_cmd = m_extra.get("launch_command")
        cmd_tokens: List[str] = []
        if isinstance(raw_cmd, list):
            cmd_tokens = [str(x) for x in raw_cmd if str(x).strip()]
        elif isinstance(raw_cmd, str) and raw_cmd.strip():
            try:
                cmd_tokens = shlex.split(raw_cmd)
            except ValueError:
                cmd_tokens = raw_cmd.split()
        if not cmd_tokens and pid is not None:
            cmd_tokens = cls._read_proc_cmdline(pid)

        binary_name = Path(cmd_tokens[0]).name if cmd_tokens else ""
        cmdline_str = " ".join(shlex.quote(t) if (" " in t or "\t" in t) else t for t in cmd_tokens)

        param_pills: List[str] = []
        seen_pills: set[str] = set()

        def add_pill(val: str) -> None:
            v = val.strip()
            if v and v.lower() not in seen_pills:
                seen_pills.add(v.lower())
                param_pills.append(v)

        w_val = ro.get("width")
        h_val = ro.get("height")
        if isinstance(w_val, (int, float)) and isinstance(h_val, (int, float)) and w_val > 0 and h_val > 0:
            add_pill(f"{int(w_val)}×{int(h_val)}")

        steps_val = ro.get("steps") or ro.get("sample_steps")
        if isinstance(steps_val, (int, float)) and steps_val > 0:
            add_pill(f"{int(steps_val)} steps")

        if "cfg_scale" in ro and ro["cfg_scale"] is not None:
            try:
                cfg_f = float(ro["cfg_scale"])
                cfg_lbl = str(int(cfg_f)) if cfg_f.is_integer() else f"{cfg_f:g}"
                add_pill(f"CFG {cfg_lbl}")
            except (ValueError, TypeError):
                pass

        ctx_val = ro.get("ctx_size")
        if isinstance(ctx_val, (int, float)) and ctx_val > 0:
            ctx_i = int(ctx_val)
            ctx_lbl = f"{round(ctx_i / 1024)}k" if ctx_i >= 1024 and ctx_i % 1024 == 0 else str(ctx_i)
            add_pill(f"CTX {ctx_lbl}")

        cap_val = ro.get("soft_pixel_cap")
        if isinstance(cap_val, (int, float)) and cap_val > 0:
            add_pill(f"Cap {round(float(cap_val) / 1_048_576.0, 1)}MP")

        handled_ro_keys = {
            "width",
            "height",
            "steps",
            "sample_steps",
            "cfg_scale",
            "ctx_size",
            "soft_pixel_cap",
        }
        for rk, rv in ro.items():
            if rk in handled_ro_keys or rk.endswith("_args") or rv is None or rv == "":
                continue
            if isinstance(rv, bool):
                if rv:
                    add_pill(rk.replace("_", "-"))
            elif isinstance(rv, (int, float, str)):
                s_rv = str(rv).strip()
                if s_rv and len(s_rv) <= 28:
                    add_pill(f"{rk.replace('_', ' ')}: {s_rv}")

        artifact_role_map = {
            "--diffusion-model": "Diffusion",
            "-m": "Model",
            "--model": "Model",
            "--llm": "Text Encoder",
            "--text-encoder": "Text Encoder",
            "--t5xxl": "T5 Encoder",
            "--clip_l": "CLIP-L",
            "--clip-l": "CLIP-L",
            "--clip_g": "CLIP-G",
            "--clip-g": "CLIP-G",
            "--vae": "VAE",
            "--taesd": "TAESD",
            "--control-net": "ControlNet",
            "--lora-model-dir": "LoRA",
            "--upscale-model": "Upscaler",
            "--mmproj": "Projector",
        }
        model_exts = (".gguf", ".safetensors", ".onnx", ".bin", ".pt", ".pth", ".ckpt", ".tflite")
        plumbing_value_flags = {
            "--port",
            "--listen-port",
            "--host",
            "--listen-ip",
            "--threads",
            "-t",
            "--log-file",
            "--output",
            "-o",
        }
        param_cli_flags = {
            "--steps": lambda v: f"{v} steps",
            "--cfg-scale": lambda v: f"CFG {v}",
            "--ctx-size": lambda v: f"CTX {round(int(v)/1024)}k" if v.isdigit() and int(v) >= 1024 else f"CTX {v}",
            "-c": lambda v: f"CTX {round(int(v)/1024)}k" if v.isdigit() and int(v) >= 1024 else f"CTX {v}",
            "--pooling": lambda v: f"pool:{v}",
            "-b": lambda v: f"batch {v}",
            "--batch-size": lambda v: f"batch {v}",
            "-ub": lambda v: f"ubatch {v}",
            "--ubatch-size": lambda v: f"ubatch {v}",
            "--parallel": lambda v: f"slots {v}",
            "-np": lambda v: f"slots {v}",
            "--sampling-method": lambda v: f"sampler {v}",
        }

        artifacts: List[Dict[str, str]] = []
        cli_flags: List[str] = []
        seen_flags: set[str] = set()

        i = 1
        n_tok = len(cmd_tokens)
        while i < n_tok:
            tok = cmd_tokens[i]
            nxt = cmd_tokens[i + 1] if (i + 1) < n_tok else None
            nxt_is_val = nxt is not None and not nxt.startswith("-")

            if tok in plumbing_value_flags:
                i += 2 if nxt_is_val else 1
                continue

            if tok in ("-W", "--width") and nxt_is_val:
                # Si height n'était pas déjà dans recipe_options, on l'ajoutera via fallback
                i += 2
                continue
            if tok in ("-H", "--height") and nxt_is_val:
                i += 2
                continue

            if tok in artifact_role_map and nxt_is_val:
                assert nxt is not None
                art_name = Path(nxt).stem or Path(nxt).name
                artifacts.append({"role": artifact_role_map[tok], "name": art_name})
                i += 2
                continue

            if tok.startswith("-") and nxt_is_val and nxt is not None and nxt.lower().endswith(model_exts):
                role_lbl = tok.lstrip("-").replace("_", " ").replace("-", " ").title() or "Artifact"
                art_name = Path(nxt).stem or Path(nxt).name
                artifacts.append({"role": role_lbl, "name": art_name})
                i += 2
                continue

            if tok in param_cli_flags and nxt_is_val and nxt is not None:
                try:
                    add_pill(param_cli_flags[tok](nxt))
                except Exception:
                    add_pill(f"{tok} {nxt}")
                i += 2
                continue

            if tok.startswith("-"):
                if nxt_is_val and nxt is not None and "/" not in nxt and "\\" not in nxt and len(nxt) <= 20:
                    flag_str = f"{tok} {nxt}"
                    if flag_str not in seen_flags:
                        seen_flags.add(flag_str)
                        cli_flags.append(flag_str)
                    i += 2
                    continue
                if tok not in seen_flags:
                    seen_flags.add(tok)
                    cli_flags.append(tok)
            i += 1

        # Si largeur/hauteur n'étaient que dans la CLI (-W / -H) et absentes de recipe_options
        if not any("×" in p for p in param_pills):
            cli_w = None
            cli_h = None
            for idx_t, t_val in enumerate(cmd_tokens[:-1]):
                if t_val in ("-W", "--width") and cmd_tokens[idx_t + 1].isdigit():
                    cli_w = int(cmd_tokens[idx_t + 1])
                elif t_val in ("-H", "--height") and cmd_tokens[idx_t + 1].isdigit():
                    cli_h = int(cmd_tokens[idx_t + 1])
            if cli_w and cli_h:
                param_pills.insert(0, f"{cli_w}×{cli_h}")

        return {
            "binary": binary_name,
            "cmdline": cmdline_str,
            "recipe_options": ro,
            "param_pills": param_pills,
            "artifacts": artifacts,
            "cli_flags": cli_flags,
            "supports_input_tokens": m_type in ("embedding", "reranking", "classification"),
        }

    @staticmethod
    def _find_proc_info(binary_tokens: tuple[str, ...]) -> tuple[Optional[int], List[str]]:
        lowered_tokens = tuple(tok.lower() for tok in binary_tokens if tok)
        if not lowered_tokens:
            return None, []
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
            if any(tok in joined for tok in lowered_tokens):
                return int(pid_dir.name), args
        return None, []

    @classmethod
    def _find_comfyui_proc(cls, port: int) -> tuple[Optional[int], List[str]]:
        pid, args = cls._find_proc_info(("comfyui", "comfy/main.py"))
        if pid is not None:
            return pid, args
        port_str = str(port)
        for pid_dir in Path("/proc").iterdir():
            if not pid_dir.name.isdigit():
                continue
            try:
                raw_cmd = (pid_dir / "cmdline").read_bytes()
            except OSError:
                continue
            if not raw_cmd:
                continue
            c_args = [a.decode("utf-8", errors="ignore") for a in raw_cmd.split(b"\x00") if a]
            if not c_args:
                continue
            joined = " ".join(c_args).lower()
            if "main.py" not in joined:
                continue
            try:
                cwd_str = os.readlink(pid_dir / "cwd").lower()
            except OSError:
                cwd_str = ""
            if "comfy" in cwd_str or (f"--port {port_str}" in joined):
                return int(pid_dir.name), c_args
        return None, []

    @staticmethod
    def _collect_proc_tree_pids(root_pid: int, max_pids: int = 32) -> List[int]:
        """Collecter un PID racine et tous ses processus enfants/descendants (ex: APIServer -> VLLM::EngineCore)."""
        pids: List[int] = [root_pid]
        seen: set[int] = {root_pid}
        idx = 0
        while idx < len(pids) and len(pids) < max_pids:
            cur = pids[idx]
            idx += 1
            task_dir = Path(f"/proc/{cur}/task")
            try:
                t_entries = list(task_dir.iterdir())
            except OSError:
                continue
            for t_dir in t_entries:
                try:
                    ch_txt = (t_dir / "children").read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    continue
                for tok in ch_txt.split():
                    if tok.isdigit():
                        cpid = int(tok)
                        if cpid not in seen:
                            seen.add(cpid)
                            pids.append(cpid)
                            if len(pids) >= max_pids:
                                break
        if len(pids) == 1:
            # Fallback si /proc/<pid>/task/<tid>/children est indisponible dans le noyau
            try:
                for p_dir in Path("/proc").iterdir():
                    if not p_dir.name.isdigit():
                        continue
                    cpid = int(p_dir.name)
                    if cpid in seen:
                        continue
                    stat_txt = (p_dir / "stat").read_text(encoding="utf-8", errors="ignore")
                    rparen = stat_txt.rfind(")")
                    if rparen < 0:
                        continue
                    fields = stat_txt[rparen + 2 :].split()
                    if len(fields) >= 2 and fields[1].isdigit() and int(fields[1]) in seen:
                        seen.add(cpid)
                        pids.append(cpid)
                        if len(pids) >= max_pids:
                            break
            except OSError:
                pass
        return pids

    @classmethod
    def _read_fdinfo_drm_split(cls, pid: Optional[int]) -> Optional[tuple[float, float, float]]:
        if pid is None:
            return None
        vram_kib = 0
        gtt_kib = 0
        seen_ids: set[str] = set()
        read_any = False
        for target_pid in cls._collect_proc_tree_pids(pid):
            fdinfo_dir = Path(f"/proc/{target_pid}/fdinfo")
            try:
                entries = list(fdinfo_dir.iterdir())
            except OSError:
                continue
            for fd_file in entries:
                try:
                    txt = fd_file.read_text(encoding="utf-8", errors="ignore")
                    read_any = True
                except OSError:
                    continue
                if "drm-driver:" not in txt:
                    continue
                drm_driver = "drm"
                client_id = None
                for line in txt.splitlines():
                    if line.startswith("drm-driver:"):
                        drm_driver = line.split(":", 1)[1].strip() or "drm"
                    elif line.startswith("drm-client-id:"):
                        client_id = line.split(":", 1)[1].strip()
                dedup_key = f"{drm_driver}:{client_id}" if client_id else None
                if dedup_key and dedup_key in seen_ids:
                    continue
                if dedup_key:
                    seen_ids.add(dedup_key)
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
        admin_metrics_ep = admin_cfg.get("metrics_endpoint", "/metrics")
        proxy_port = int(proxy_cfg.get("port", 13306))

        health_url = f"http://{admin_host}:{admin_port}{health_ep}"
        admin_models_url = f"http://{admin_host}:{admin_port}{models_ep}"
        admin_metrics_url = f"http://{admin_host}:{admin_port}{admin_metrics_ep}"
        health_data, admin_models_data, admin_metrics_raw = await asyncio.gather(
            asyncio.to_thread(self._http_get_json, health_url, 1.0),
            asyncio.to_thread(self._http_get_json, admin_models_url, 1.0),
            asyncio.to_thread(self._http_get_text, admin_metrics_url, 1.0),
        )
        lemonade_prom = self._parse_lemonade_prometheus(admin_metrics_raw)
        prom_by_model: Dict[str, Dict[str, Any]] = lemonade_prom.get("by_model", {})
        prom_pool_limits: Dict[str, int] = lemonade_prom.get("pool_limits", {})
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
        primary_llm_idx: Optional[int] = None
        loaded_dicts: List[Dict[str, Any]] = []

        if isinstance(health_data, dict):
            loaded_dicts = [
                m for m in (health_data.get("all_models_loaded") or []) if isinstance(m, dict)
            ]
            for idx_m, cand_m in enumerate(loaded_dicts):
                if self._is_primary_llm_candidate(cand_m):
                    primary_llm_idx = idx_m
                    break

            if primary_llm_idx is not None:
                m_info = loaded_dicts[primary_llm_idx]
                model_name = m_info.get("model_name") or health_data.get("model_loaded") or model_name
                if isinstance(m_info.get("pid"), int):
                    pid = m_info["pid"]
                if isinstance(m_info.get("launch_command"), list):
                    launch_args = [str(x) for x in m_info["launch_command"]]
                elif not launch_args and pid is not None:
                    launch_args = self._read_proc_cmdline(pid)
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
            else:
                non_llm_pids = {
                    m.get("pid") for m in loaded_dicts if isinstance(m.get("pid"), int)
                }
                if pid in non_llm_pids:
                    pid = None
                    cmd_args = []
                    launch_args = []
                elif not loaded_dicts and health_data.get("model_loaded"):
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
            extra_candidates = [
                (idx_m, m_item)
                for idx_m, m_item in enumerate(loaded_dicts)
                if idx_m != primary_llm_idx
            ]
            for list_pos, (orig_idx, m_extra) in enumerate(extra_candidates, 1):
                b_url = str(m_extra.get("backend_url") or "")
                parsed_b = urllib.parse.urlparse(b_url)
                e_host = parsed_b.hostname or v_host
                e_port = parsed_b.port or (v_port + list_pos)
                e_path = parsed_b.path or "/v1"
                e_dev = str(m_extra.get("device") or "gpu").upper()
                e_recipe = str(m_extra.get("recipe") or "llamacpp").strip().lower()
                e_type = str(m_extra.get("type") or "").strip().lower()
                e_slot_pool = str(m_extra.get("slot_pool") or "").strip()
                e_is_llm = self._is_primary_llm_candidate(m_extra)

                e_slots = None
                if e_is_llm:
                    e_slots_url = f"http://{e_host}:{e_port}{slots_ep}"
                    e_slots = await asyncio.to_thread(self._http_get_json, e_slots_url, 0.8)

                ro_extra_raw = m_extra.get("recipe_options")
                ro_extra = ro_extra_raw if isinstance(ro_extra_raw, dict) else {}
                e_ctx = int(ro_extra.get("ctx_size") or (32768 if e_is_llm else 0))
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
                e_gb, e_proc_uptime = await asyncio.gather(
                    asyncio.to_thread(self._read_fdinfo_drm_gb, e_pid),
                    asyncio.to_thread(self._read_proc_uptime_sec, e_pid),
                )
                e_model_name = str(m_extra.get("model_name") or f"Model :{e_port}")
                e_ckpt = str(m_extra.get("checkpoint") or "")
                e_est_size = round(float(catalog_sizes.get(e_model_name) or catalog_sizes.get(e_ckpt) or 0.0), 1)
                e_is_busy = bool(
                    m_extra.get("is_busy", False) or m_extra.get("is_streaming", False) or e_active_slots
                )
                e_uma_source = "fdinfo" if e_gb is not None else ("catalog_est" if e_est_size > 0 else "unknown")
                e_idle_sec = self._compute_idle_seconds(m_extra.get("last_use"), e_is_busy)

                m_prom = prom_by_model.get(e_model_name) or prom_by_model.get(e_ckpt) or {}
                mm_det = self._extract_multimodal_details(m_extra, e_pid)

                extra_lemonade.append({
                    "id": f"lemonade-{orig_idx}-{e_port}",
                    "online": bool(m_extra.get("backend_alive", True)),
                    "is_busy": e_is_busy,
                    "is_llm": e_is_llm,
                    "status": "RUN" if e_is_busy else "IDLE",
                    "engine": "LEMONADE",
                    "recipe": e_recipe,
                    "model_type": e_type or ("llm" if e_is_llm else e_recipe),
                    "slot_pool": e_slot_pool,
                    "pool_max": prom_pool_limits.get(e_type, 1) if e_type else 1,
                    "device": e_dev,
                    "badge": f"[LEMONADE · {e_dev}]",
                    "model": e_model_name,
                    "checkpoint": e_ckpt,
                    "host": f"http://{e_host}",
                    "port": e_port,
                    "endpoint": f":{e_port}{e_path}",
                    "backend_url": b_url or f"http://{e_host}:{e_port}{e_path}",
                    "speed_tps": e_tps if e_is_llm else float(m_prom.get("tokens_per_second") or 0.0),
                    "uma_alloc_gb": round(float(e_gb), 1) if e_gb is not None else 0.0,
                    "uma_source": e_uma_source,
                    "est_size_gb": e_est_size,
                    "uma_estimated": False,
                    "kv_used_tokens": e_used if e_is_llm else 0,
                    "kv_max_tokens": e_ctx if e_is_llm else 0,
                    "kv_pct": min(100, round((e_used / max(1, e_ctx)) * 100)) if (e_is_llm and e_ctx > 0) else 0,
                    "idle_seconds": e_idle_sec,
                    "proc_uptime_sec": e_proc_uptime,
                    "prom_requests_total": int(m_prom.get("requests_total") or 0),
                    "prom_input_tokens_total": int(m_prom.get("input_tokens_total") or 0),
                    "prom_output_tokens_total": int(m_prom.get("output_tokens_total") or 0),
                    "prom_prompt_tokens_total": int(m_prom.get("prompt_tokens_total") or 0),
                    "prom_cache_tokens_total": int(m_prom.get("cache_tokens_total") or 0),
                    "prom_ttft_sec": float(m_prom.get("ttft_seconds") or 0.0),
                    "binary": mm_det["binary"],
                    "cmdline": mm_det["cmdline"],
                    "recipe_options": mm_det["recipe_options"],
                    "param_pills": mm_det["param_pills"],
                    "artifacts": mm_det["artifacts"],
                    "cli_flags": mm_det["cli_flags"],
                    "supports_input_tokens": mm_det["supports_input_tokens"],
                    "flags": [f"Device {e_dev}", e_recipe] + ([e_type] if e_type else []),
                    "client_name": "Lemonade",
                })

        primary_est_size = round(float(catalog_sizes.get(model_name) or catalog_sizes.get(ckpt_str) or 0.0), 1)
        raw_llama_backend = str(recipe_opts.get("llamacpp_backend") or "").strip().lower()
        joined_launch_low = " ".join(launch_args).lower()
        is_llama_rocm = ("rocm" in raw_llama_backend) or ("hip" in raw_llama_backend) or ("/rocm/" in joined_launch_low)
        vk_badge = "[LEMONADE · ROCm]" if is_llama_rocm else "[VULKAN]"
        vk_engine_label = "ROCm (llama-server)" if is_llama_rocm else "Vulkan (llama-server)"
        return {
            "online": online,
            "lemonade_prometheus": lemonade_prom,
            "llamacpp_backend": "rocm" if is_llama_rocm else "vulkan",
            "badge": vk_badge,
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
                "engine": vk_engine_label,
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
        pid, cmd_args = await asyncio.to_thread(
            self._find_proc_info,
            ("vllm.entrypoints", "vllm serve", "/bin/vllm", "vllm_engine", "VLLM::EngineCore"),
        )

        metrics_raw, models_data, fdinfo_split = await asyncio.gather(
            asyncio.to_thread(self._http_get_text, metrics_url, 1.5),
            asyncio.to_thread(self._http_get_json, models_url, 1.0),
            asyncio.to_thread(self._read_fdinfo_drm_split, pid),
        )
        fdinfo_gb = fdinfo_split[0] if fdinfo_split is not None else None
        fdinfo_vram_gb = fdinfo_split[1] if fdinfo_split is not None else None
        fdinfo_gtt_gb = fdinfo_split[2] if fdinfo_split is not None else None

        model_name = "vLLM ROCm (Inactif)"
        vllm_max_len = 0
        if isinstance(models_data, dict):
            d_list = models_data.get("data") or []
            if d_list and isinstance(d_list[0], dict):
                if d_list[0].get("id"):
                    model_name = str(d_list[0]["id"])
                if isinstance(d_list[0].get("max_model_len"), int):
                    vllm_max_len = int(d_list[0]["max_model_len"])

        cmd_joined = " ".join(cmd_args)
        if vllm_max_len <= 0 and cmd_args:
            for idx_a, arg_v in enumerate(cmd_args):
                if arg_v == "--max-model-len" and idx_a + 1 < len(cmd_args) and cmd_args[idx_a + 1].isdigit():
                    vllm_max_len = int(cmd_args[idx_a + 1])
                    break
                if arg_v.startswith("--max-model-len="):
                    tail_v = arg_v.split("=", 1)[1]
                    if tail_v.isdigit():
                        vllm_max_len = int(tail_v)
                        break

        m_low = model_name.lower()
        c_low = cmd_joined.lower()
        if "awq" in m_low or "awq" in c_low or "compressed-tensors" in c_low:
            vllm_quant = "AWQ 4-bit"
        elif "gptq" in m_low or "gptq" in c_low or "int4" in m_low:
            vllm_quant = "GPTQ 4-bit"
        elif "mxfp4" in m_low or "fp4" in m_low or "gpt-oss" in m_low:
            vllm_quant = "MXFP4"
        elif "fp8" in m_low or "fp8" in c_low:
            vllm_quant = "FP8"
        else:
            vllm_quant = "BF16/FP16"
        vllm_flags: List[str] = ["/dev/kfd", "PagedAttention"]
        if "--enforce-eager" in cmd_joined:
            vllm_flags.append("enforce-eager")
        if "--enable-prefix-caching" in cmd_joined:
            vllm_flags.append("APC")
        if vllm_max_len > 0:
            vllm_flags.append(f"ctx {round(vllm_max_len / 1024)}k" if vllm_max_len >= 1024 else f"ctx {vllm_max_len}")

        if not metrics_raw:
            self._prev_vllm_gen_tok = None
            self._prev_vllm_ts = None
            self._prev_vllm_itl_sum = 0.0
            self._prev_vllm_itl_cnt = 0.0
            self._prev_vllm_prefill_tok = 0.0
            self._prev_vllm_ttft_sum = 0.0
            self._prev_vllm_ttft_cnt = 0.0
            self._last_vllm_tps = 0.0
            self._last_vllm_pp_tps = 0
            return {
                "online": False,
                "badge": "[ROCm 7.x]",
                "model": model_name,
                "host": f"http://{r_host}",
                "port": r_port,
                "running_reqs": 0,
                "waiting_reqs": 0,
                "speed_tps": 0.0,
                "speed_pp_tps": 0,
                "gtt_pool_gb": fdinfo_gb or 0.0,
                "vram_gb": fdinfo_vram_gb or 0.0,
                "gtt_gb": fdinfo_gtt_gb or 0.0,
                "gtt_pool_pct": 0.0,
                "gtt_active_gb": 0.0,
                "paged_cache_pct": 0,
                "prefix_cache_hit_pct": 0,
                "preemptions": 0,
                "avg_ttft_sec": 0.0,
                "ctx_max_tokens": vllm_max_len,
                "local_generated_tokens": 0,
                "local_prompt_tokens": 0,
                "local_served_tokens": 0,
                "flags": vllm_flags,
                "client_name": "API Direct",
                "client_port": webui_port,
                "vllm_requests": [],
                "model_config": {
                    "online": False,
                    "engine": "ROCm 7.x (vLLM)",
                    "model": model_name,
                    "checkpoint": model_name,
                    "quant": vllm_quant,
                    "pid": pid,
                    "port": r_port,
                    "uma_gb": fdinfo_gb,
                    "ctx_size": vllm_max_len,
                    "parallel_slots": 0,
                    "ngl": "ALL",
                    "flash_attn": True,
                    "kv_cache": "PagedAttention",
                    "cache_reuse": "APC" if "--enable-prefix-caching" in cmd_joined else None,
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
        # Support vLLM V1 (vllm:kv_cache_usage_perc) + v0 (vllm:gpu_cache_usage_perc / factor)
        kv_raw = float(
            prom.get(
                "vllm:kv_cache_usage_perc",
                prom.get("vllm:gpu_cache_usage_perc", prom.get("vllm:gpu_cache_usage_factor", 0.0)),
            )
        )
        kv_pct_float = kv_raw * 100.0 if 0.0 <= kv_raw <= 1.0 else kv_raw
        paged_pct = min(100, max(0, round(kv_pct_float)))

        hit_rate = float(prom.get("vllm:prefix_cache_hit_rate", prom.get("vllm:gpu_prefix_cache_hit_rate", 0.0)))
        if hit_rate <= 0.0:
            p_queries = float(
                prom.get("vllm:prefix_cache_queries_total", prom.get("vllm:gpu_prefix_cache_queries_total", 0.0))
            )
            p_hits = float(
                prom.get("vllm:prefix_cache_hits_total", prom.get("vllm:gpu_prefix_cache_hits_total", 0.0))
            )
            if p_queries > 0.0:
                hit_rate = p_hits / p_queries
        hit_pct_float = hit_rate * 100.0 if 0.0 <= hit_rate <= 1.0 else hit_rate
        prefix_hit_pct = min(100, max(0, round(hit_pct_float)))
        preemptions = int(prom.get("vllm:num_preemptions_total", prom.get("vllm:num_preemptions", 0)))

        ttft_sum = float(prom.get("vllm:time_to_first_token_seconds_sum", 0.0))
        ttft_cnt = float(prom.get("vllm:time_to_first_token_seconds_count", 0.0))
        avg_ttft = round(ttft_sum / ttft_cnt, 2) if ttft_cnt > 0 else 0.0

        gen_tot = int(prom.get("vllm:generation_tokens_total", prom.get("vllm:iteration_tokens_total", 0.0)))
        prompt_tot = int(prom.get("vllm:prompt_tokens_total", 0.0))
        served_tot = gen_tot + prompt_tot

        # Débit Prefill (PP tok/s) synchronisé sur l'incrément de ttft_cnt (prefill_tok pouvant précéder ttft_sum d'un tick)
        prefill_tok = float(prom.get("vllm:request_prefill_kv_computed_tokens_sum", 0.0)) or float(prompt_tot)
        if ttft_cnt < self._prev_vllm_ttft_cnt or ttft_sum < self._prev_vllm_ttft_sum or prefill_tok < self._prev_vllm_prefill_tok:
            self._prev_vllm_ttft_cnt = 0.0
            self._prev_vllm_ttft_sum = 0.0
            self._prev_vllm_prefill_tok = 0.0
        if ttft_cnt > self._prev_vllm_ttft_cnt:
            d_ttft = ttft_sum - self._prev_vllm_ttft_sum
            d_pp_tok = prefill_tok - self._prev_vllm_prefill_tok
            if self._prev_vllm_ttft_cnt > 0.0 and d_ttft > 0.005 and d_pp_tok >= 1.0:
                self._last_vllm_pp_tps = int(round(d_pp_tok / d_ttft))
            elif ttft_sum > 0.005 and prefill_tok >= 1.0:
                self._last_vllm_pp_tps = int(round(prefill_tok / ttft_sum))
            self._prev_vllm_ttft_cnt = ttft_cnt
            self._prev_vllm_ttft_sum = ttft_sum
            self._prev_vllm_prefill_tok = prefill_tok

        # Débit Decode (TG tok/s) : inter_token_latency_seconds V1 (prioritaire sur fin de requête) + delta monotone temps réel
        itl_sum = float(
            prom.get(
                "vllm:inter_token_latency_seconds_sum",
                prom.get("vllm:time_per_output_token_seconds_sum", 0.0),
            )
        )
        itl_cnt = float(
            prom.get(
                "vllm:inter_token_latency_seconds_count",
                prom.get("vllm:time_per_output_token_seconds_count", 0.0),
            )
        )
        if itl_cnt < self._prev_vllm_itl_cnt or itl_sum < self._prev_vllm_itl_sum:
            self._prev_vllm_itl_sum = 0.0
            self._prev_vllm_itl_cnt = 0.0
        d_itl_sum = itl_sum - self._prev_vllm_itl_sum
        d_itl_cnt = itl_cnt - self._prev_vllm_itl_cnt
        self._prev_vllm_itl_sum = itl_sum
        self._prev_vllm_itl_cnt = itl_cnt

        now_mono = time.monotonic()
        live_tps = 0.0
        if d_itl_sum > 0.005 and d_itl_cnt >= 1.0:
            live_tps = round(d_itl_cnt / d_itl_sum, 1)
            self._last_vllm_tps = live_tps
        elif self._prev_vllm_gen_tok is not None and self._prev_vllm_ts is not None:
            dt = now_mono - self._prev_vllm_ts
            d_tok = gen_tot - self._prev_vllm_gen_tok
            if d_tok < 0:
                self._prev_vllm_gen_tok = gen_tot
            elif dt >= 0.05 and d_tok > 0:
                win_tps = round(d_tok / dt, 1)
                if running > 0 or self._last_vllm_tps <= 0.0:
                    live_tps = win_tps
                    self._last_vllm_tps = win_tps
                else:
                    live_tps = self._last_vllm_tps
        self._prev_vllm_gen_tok = gen_tot
        self._prev_vllm_ts = now_mono

        if live_tps > 0.0:
            speed_tps = live_tps
        elif self._last_vllm_tps > 0.0:
            speed_tps = self._last_vllm_tps
        elif itl_sum > 0.005 and itl_cnt >= 1.0:
            speed_tps = round(itl_cnt / itl_sum, 1)
            self._last_vllm_tps = speed_tps
        else:
            decode_sum = float(prom.get("vllm:request_decode_time_seconds_sum", 0.0))
            e2e_sum = float(prom.get("vllm:e2e_request_latency_seconds_sum", 0.0))
            if decode_sum > 0.0 and gen_tot > 0:
                speed_tps = round(gen_tot / decode_sum, 1)
            elif e2e_sum > 0.0 and gen_tot > 0:
                speed_tps = round(gen_tot / e2e_sum, 1)
            else:
                speed_tps = 0.0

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
            "speed_pp_tps": self._last_vllm_pp_tps,
            "gtt_pool_gb": round(pool_gb, 1),
            "vram_gb": round(fdinfo_vram_gb, 1) if fdinfo_vram_gb is not None else None,
            "gtt_gb": round(fdinfo_gtt_gb, 1) if fdinfo_gtt_gb is not None else None,
            "gtt_pool_pct": 0.0,
            "gtt_active_gb": active_gb,
            "paged_cache_pct": paged_pct,
            "prefix_cache_hit_pct": prefix_hit_pct,
            "preemptions": preemptions,
            "avg_ttft_sec": avg_ttft,
            "ctx_max_tokens": vllm_max_len,
            "local_generated_tokens": gen_tot,
            "local_prompt_tokens": prompt_tot,
            "local_served_tokens": served_tot,
            "flags": vllm_flags,
            "client_name": "API Direct",
            "client_port": webui_port,
            "vllm_requests": [],
            "model_config": {
                "online": True,
                "engine": "ROCm 7.x (vLLM)",
                "model": model_name,
                "checkpoint": model_name,
                "quant": vllm_quant,
                "pid": pid,
                "port": r_port,
                "uma_gb": round(pool_gb, 1),
                "ctx_size": vllm_max_len,
                "parallel_slots": running,
                "ngl": "ALL",
                "flash_attn": True,
                "kv_cache": "PagedAttention",
                "cache_reuse": "APC" if "--enable-prefix-caching" in cmd_joined else None,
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

    @staticmethod
    def _parse_comfy_prompt_graph(graph: Any) -> Dict[str, Any]:
        """Extrait le modèle principal, les artefacts secondaires, la modalité (video/audio/image) et les hyperparamètres d'un graphe ComfyUI."""
        if not isinstance(graph, dict):
            return {}

        primary_candidates: List[tuple[int, str]] = []
        artifacts: List[Dict[str, str]] = []
        seen_artifacts: set[str] = set()
        class_types_low: List[str] = []
        steps_val: Optional[int] = None
        cfg_val: Optional[float] = None
        sampler_val: Optional[str] = None
        scheduler_val: Optional[str] = None
        width_val: Optional[int] = None
        height_val: Optional[int] = None
        frames_val: Optional[int] = None

        primary_loader_classes = {
            "unetloadergguf": 1,
            "unetloader": 1,
            "diffusionmodelloader": 1,
            "loaddiffusionmodel": 1,
            "wanvideomodelloader": 1,
            "checkpointloadersimple": 2,
            "checkpointloader": 2,
            "audioldmloader": 2,
            "stableaudioloader": 2,
        }
        model_exts = (".safetensors", ".gguf", ".ckpt", ".pt", ".pth", ".bin", ".sft")

        for node in graph.values():
            if not isinstance(node, dict):
                continue
            c_type = str(node.get("class_type") or "")
            c_low = c_type.lower()
            if c_low:
                class_types_low.append(c_low)
            inputs = node.get("inputs")
            if not isinstance(inputs, dict):
                continue

            # Extraction hyperparamètres (KSampler / Latent / Video)
            if steps_val is None and isinstance(inputs.get("steps"), (int, float)):
                steps_val = int(inputs["steps"])
            if cfg_val is None and isinstance(inputs.get("cfg"), (int, float)):
                cfg_val = round(float(inputs["cfg"]), 2)
            if sampler_val is None and isinstance(inputs.get("sampler_name"), str):
                sampler_val = inputs["sampler_name"]
            if scheduler_val is None and isinstance(inputs.get("scheduler"), str):
                scheduler_val = inputs["scheduler"]
            if width_val is None and isinstance(inputs.get("width"), int) and inputs["width"] > 0:
                width_val = int(inputs["width"])
            if height_val is None and isinstance(inputs.get("height"), int) and inputs["height"] > 0:
                height_val = int(inputs["height"])
            for f_key in ("length", "num_frames", "frame_count", "video_frames", "frames"):
                if frames_val is None and isinstance(inputs.get(f_key), int) and inputs[f_key] > 1:
                    frames_val = int(inputs[f_key])

            # Extraction modèles & artefacts
            for k_in, v_in in inputs.items():
                if not isinstance(v_in, str) or not v_in.strip():
                    continue
                val_str = v_in.strip()
                val_base = Path(val_str).name
                val_low = val_base.lower()
                k_low = k_in.lower()
                has_ext = any(val_low.endswith(ext) for ext in model_exts)
                is_model_key = any(
                    tok in k_low
                    for tok in ("ckpt_name", "unet_name", "model_name", "gguf_name", "diffusion", "lora_name", "vae_name", "clip_name", "audio_model")
                )
                if not (has_ext or is_model_key):
                    continue

                if c_low in primary_loader_classes or any(tok in k_low for tok in ("unet_name", "ckpt_name", "diffusion")):
                    prio = primary_loader_classes.get(c_low, 2)
                    primary_candidates.append((prio, val_base))
                elif "clip" in c_low or "clip" in k_low:
                    if val_base not in seen_artifacts:
                        seen_artifacts.add(val_base)
                        artifacts.append({"role": "CLIP", "file": val_base})
                elif "vae" in c_low or "vae" in k_low:
                    if val_base not in seen_artifacts:
                        seen_artifacts.add(val_base)
                        artifacts.append({"role": "VAE", "file": val_base})
                elif "lora" in c_low or "lora" in k_low:
                    if val_base not in seen_artifacts:
                        seen_artifacts.add(val_base)
                        artifacts.append({"role": "LoRA", "file": val_base})
                else:
                    primary_candidates.append((4, val_base))

        primary_candidates.sort(key=lambda item: item[0])
        primary_model = primary_candidates[0][1] if primary_candidates else ""

        if primary_model and primary_model not in seen_artifacts:
            artifacts.insert(0, {"role": "Model", "file": primary_model})

        joined_signals = " ".join(class_types_low) + " " + primary_model.lower()
        video_tokens = (
            "wan",
            "hunyuanvideo",
            "ltx",
            "cogvideo",
            "mochi",
            "animatediff",
            "vhs_videocombine",
            "savewebm",
            "savevideo",
            "saveanimatedwebp",
            "flf2v",
            "i2v",
            "t2v",
            "svd",
        )
        audio_tokens = (
            "ace_step",
            "acestep",
            "stableaudio",
            "audioldm",
            "musicgen",
            "saveaudio",
            "vhs_audio",
            "mmaudio",
        )
        if any(tok in joined_signals for tok in video_tokens) or (frames_val is not None and frames_val > 1):
            m_type = "video"
        elif any(tok in joined_signals for tok in audio_tokens):
            m_type = "audio"
        else:
            m_type = "image"

        param_pills: List[Dict[str, str]] = []
        recipe_opts: Dict[str, Any] = {}
        if width_val and height_val:
            res_str = f"{width_val}×{height_val}"
            param_pills.append({"label": "Res", "value": res_str})
            recipe_opts["resolution"] = res_str
        if frames_val and m_type == "video":
            param_pills.append({"label": "Frames", "value": str(frames_val)})
            recipe_opts["frames"] = frames_val
        if steps_val is not None:
            param_pills.append({"label": "Steps", "value": str(steps_val)})
            recipe_opts["steps"] = steps_val
        if cfg_val is not None:
            param_pills.append({"label": "CFG", "value": str(cfg_val)})
            recipe_opts["cfg"] = cfg_val
        if sampler_val:
            s_full = f"{sampler_val}/{scheduler_val}" if scheduler_val else sampler_val
            param_pills.append({"label": "Sampler", "value": s_full})
            recipe_opts["sampler"] = s_full

        return {
            "model": primary_model,
            "model_type": m_type,
            "param_pills": param_pills,
            "artifacts": artifacts[:5],
            "recipe_options": recipe_opts,
        }

    async def poll_comfyui(self) -> List[Dict[str, Any]]:
        """
        Sonde non-bloquante ComfyUI (:8188) :
        - 1 Hz rapide sur GET /queue (< 5 ms) + /proc/<pid>/fdinfo/* (VRAM+GTT ROCm réel)
        - Cache TTL 15s sur GET /system_stats (évite le blocage ~1s de torch.cuda.mem_get_info)
        - GET /history?max_items=1 uniquement à l'amorçage ou sur transition de file/prompt
        """
        services = self._services()
        c_cfg = services.get("comfyui", {})
        if c_cfg.get("enabled") is False:
            return []

        c_host = str(c_cfg.get("host", "127.0.0.1"))
        c_port = int(c_cfg.get("port", 8188))
        queue_ep = str(c_cfg.get("queue_endpoint", "/queue"))
        stats_ep = str(c_cfg.get("stats_endpoint", "/system_stats"))
        hist_ep = str(c_cfg.get("history_endpoint", "/history?max_items=1"))

        queue_url = f"http://{c_host}:{c_port}{queue_ep}"
        stats_url = f"http://{c_host}:{c_port}{stats_ep}"
        hist_url = f"http://{c_host}:{c_port}{hist_ep}"

        queue_data, proc_pair = await asyncio.gather(
            asyncio.to_thread(self._http_get_json, queue_url, 1.2),
            asyncio.to_thread(self._find_comfyui_proc, c_port),
        )
        if not isinstance(queue_data, dict):
            self._comfy_last_queue_sig = None
            return []

        pid, cmd_args = proc_pair
        fdinfo_split, proc_uptime = await asyncio.gather(
            asyncio.to_thread(self._read_fdinfo_drm_split, pid),
            asyncio.to_thread(self._read_proc_uptime_sec, pid),
        )
        fdinfo_gb = fdinfo_split[0] if fdinfo_split is not None else None
        fdinfo_vram_gb = fdinfo_split[1] if fdinfo_split is not None else None
        fdinfo_gtt_gb = fdinfo_split[2] if fdinfo_split is not None else None

        now_mono = time.monotonic()
        now_wall = time.time()
        if self._comfy_stats_cache is None or (now_mono - self._comfy_stats_ts) >= 15.0:
            fresh_stats = await asyncio.to_thread(self._http_get_json, stats_url, 1.8)
            if isinstance(fresh_stats, dict):
                self._comfy_stats_cache = fresh_stats
                self._comfy_stats_ts = now_mono

        stats_obj: Dict[str, Any] = self._comfy_stats_cache if isinstance(self._comfy_stats_cache, dict) else {}
        raw_sys = stats_obj.get("system")
        sys_info: Dict[str, Any] = raw_sys if isinstance(raw_sys, dict) else {}
        raw_devs = stats_obj.get("devices")
        dev0: Dict[str, Any] = (
            raw_devs[0] if (isinstance(raw_devs, list) and raw_devs and isinstance(raw_devs[0], dict)) else {}
        )

        torch_ver = str(sys_info.get("pytorch_version") or "")
        comfy_ver = str(sys_info.get("comfyui_version") or "")
        dev_name = str(dev0.get("name") or "")
        dev_type = str(dev0.get("type") or "").lower()
        is_rocm = (
            "rocm" in torch_ver.lower()
            or "hip" in torch_ver.lower()
            or "gfx" in dev_name.lower()
            or "radeon" in dev_name.lower()
            or "amd" in dev_name.lower()
            or dev_type == "hip"
        )
        dev_label = "ROCm" if is_rocm else "GPU"

        q_running = queue_data.get("queue_running") if isinstance(queue_data.get("queue_running"), list) else []
        q_pending = queue_data.get("queue_pending") if isinstance(queue_data.get("queue_pending"), list) else []
        is_busy = len(q_running) > 0
        if is_busy:
            self._comfy_last_busy_ts = now_wall

        active_prompt_id = ""
        if q_running and isinstance(q_running[0], list) and len(q_running[0]) >= 3:
            active_prompt_id = str(q_running[0][1] or "")
            live_graph = q_running[0][2]
            parsed_live = self._parse_comfy_prompt_graph(live_graph)
            if parsed_live.get("model") or not self._comfy_last_workflow:
                self._comfy_last_workflow = parsed_live

        cur_sig = (len(q_running), len(q_pending), active_prompt_id)
        need_history = (not self._comfy_history_primed) or (
            self._comfy_last_queue_sig is not None and cur_sig != self._comfy_last_queue_sig and not is_busy
        )
        self._comfy_last_queue_sig = cur_sig

        if need_history:
            hist_data = await asyncio.to_thread(self._http_get_json, hist_url, 0.9)
            if isinstance(hist_data, dict):
                for p_id, entry in hist_data.items():
                    if not isinstance(entry, dict):
                        continue
                    status_d = entry.get("status") if isinstance(entry.get("status"), dict) else {}
                    completed_ok = bool(status_d.get("completed", True))
                    if p_id not in self._comfy_seen_prompts and completed_ok:
                        self._comfy_seen_prompts.add(str(p_id))
                        if self._comfy_history_primed:
                            self._comfy_completed_reqs += 1
                        elif self._comfy_completed_reqs == 0:
                            self._comfy_completed_reqs = 1
                    prompt_arr = entry.get("prompt")
                    if isinstance(prompt_arr, list) and len(prompt_arr) >= 3 and isinstance(prompt_arr[2], dict):
                        parsed_hist = self._parse_comfy_prompt_graph(prompt_arr[2])
                        if parsed_hist:
                            self._comfy_last_workflow = parsed_hist
                self._comfy_history_primed = True

        wf = self._comfy_last_workflow or {}
        uma_gb = round(float(fdinfo_gb), 1) if fdinfo_gb is not None else 0.0
        uma_source = "fdinfo" if fdinfo_gb is not None else "comfyui_idle"
        wf_type = str(wf.get("model_type") or "image")
        wf_model = str(wf.get("model") or ("ComfyUI Ready (VRAM Loaded)" if uma_gb >= 1.0 else "ComfyUI Ready (Idle)"))

        idle_sec: Optional[int] = 0 if is_busy else (
            max(0, int(now_wall - self._comfy_last_busy_ts)) if self._comfy_last_busy_ts is not None else proc_uptime
        )

        cli_clean = self._sanitize_cmdline(cmd_args)
        cli_flags: List[str] = []
        for idx_c, tok_c in enumerate(cmd_args[1:], 1):
            if tok_c.startswith("-"):
                nxt_c = cmd_args[idx_c + 1] if (idx_c + 1 < len(cmd_args) and not cmd_args[idx_c + 1].startswith("-")) else ""
                cli_flags.append(f"{tok_c} {nxt_c}".strip())

        flags_list = [f"Device {dev_label}", wf_type]
        if comfy_ver:
            flags_list.append(f"v{comfy_ver}")
        if len(q_pending) > 0:
            flags_list.append(f"Queue {len(q_pending)}")

        param_pills = list(wf.get("param_pills") or [])
        if comfy_ver:
            param_pills.append({"label": "Core", "value": f"v{comfy_ver}"})
        if len(q_running) > 0 or len(q_pending) > 0:
            param_pills.append({"label": "Queue", "value": f"{len(q_running)} run / {len(q_pending)} wait"})

        return [
            {
                "id": f"comfyui-0-{c_port}",
                "meter_key": f"COMFYUI:{c_port}",
                "online": True,
                "is_busy": is_busy,
                "is_llm": False,
                "status": "RUN" if is_busy else "IDLE",
                "engine": "COMFYUI",
                "recipe": "rocm" if is_rocm else "gpu",
                "backend_family": "rocm" if is_rocm else "gpu",
                "model_type": wf_type,
                "slot_pool": f"comfyui_{wf_type}",
                "pool_max": 1,
                "device": dev_label,
                "badge": f"[COMFYUI · {dev_label}]",
                "model": wf_model,
                "checkpoint": wf_model,
                "host": f"http://{c_host}",
                "port": c_port,
                "endpoint": f":{c_port}{queue_ep}",
                "backend_url": f"http://{c_host}:{c_port}",
                "speed_tps": 0.0,
                "uma_alloc_gb": uma_gb,
                "vram_gb": round(fdinfo_vram_gb, 1) if fdinfo_vram_gb is not None else None,
                "gtt_gb": round(fdinfo_gtt_gb, 1) if fdinfo_gtt_gb is not None else None,
                "uma_source": uma_source,
                "est_size_gb": uma_gb,
                "uma_estimated": False,
                "kv_used_tokens": 0,
                "kv_max_tokens": 0,
                "kv_pct": 0,
                "queue_running": len(q_running),
                "queue_pending": len(q_pending),
                "idle_seconds": idle_sec,
                "proc_uptime_sec": proc_uptime,
                "prom_requests_total": self._comfy_completed_reqs,
                "prom_input_tokens_total": 0,
                "prom_output_tokens_total": 0,
                "prom_prompt_tokens_total": 0,
                "prom_cache_tokens_total": 0,
                "prom_ttft_sec": 0.0,
                "binary": f"ComfyUI {('v' + comfy_ver) if comfy_ver else ''}".strip(),
                "cmdline": cli_clean,
                "recipe_options": dict(wf.get("recipe_options") or {}),
                "param_pills": param_pills,
                "artifacts": list(wf.get("artifacts") or []),
                "cli_flags": cli_flags[:8],
                "supports_input_tokens": False,
                "flags": flags_list,
                "client_name": "ComfyUI Web",
            }
        ]

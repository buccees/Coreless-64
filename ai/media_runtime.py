"""Creator Studio local media inference adapter.

The Coreless local server remains the user-facing API and security boundary.
This adapter delegates image inference to a ComfyUI worker bound to loopback
on the Coreless host. Model weights and generated assets stay outside Git.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import secrets
import threading
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import Request, urlopen
import uuid


class CreatorMediaRuntime:
    """Generate real images through a locally hosted ComfyUI API worker."""

    def __init__(
        self, *, endpoint: str | None = None, library_dir: str | Path | None = None,
        checkpoint: str | None = None, workflow_path: str | Path | None = None,
        video_workflow_path: str | Path | None = None, video_model: str | None = None,
        token: str | None = None, timeout: float = 12.0,
    ) -> None:
        self.endpoint = (endpoint or os.getenv(
            "CORELESS_MEDIA_ENGINE_URL", "http://127.0.0.1:8188"
        )).rstrip("/")
        parsed = urlsplit(self.endpoint)
        if (
            parsed.scheme not in ("http", "https")
            or parsed.hostname not in ("127.0.0.1", "localhost", "::1")
            or parsed.username or parsed.password or parsed.path not in ("", "/")
            or parsed.query or parsed.fragment
        ):
            raise ValueError("media engine must be an HTTP(S) loopback URL without credentials or a path")
        self.library_dir = Path(library_dir or os.getenv(
            "CORELESS_CREATOR_LIBRARY_DIR",
            Path(__file__).resolve().parents[1] / "data" / "creator-assets",
        )).expanduser()
        self.checkpoint = checkpoint or os.getenv("CORELESS_MEDIA_IMAGE_CHECKPOINT", "")
        configured_workflow = workflow_path or os.getenv("CORELESS_MEDIA_IMAGE_WORKFLOW", "")
        self.workflow_path = Path(configured_workflow).expanduser() if configured_workflow else None
        configured_video_workflow = video_workflow_path or os.getenv("CORELESS_MEDIA_VIDEO_WORKFLOW", "")
        self.video_workflow_path = Path(configured_video_workflow).expanduser() if configured_video_workflow else None
        self.video_model = video_model or os.getenv("CORELESS_MEDIA_VIDEO_MODEL", "")
        self.token = token or os.getenv("CORELESS_MEDIA_ENGINE_TOKEN")
        self.timeout = max(1.0, float(timeout))
        self._lock = threading.RLock()
        self._jobs: dict[str, dict] = {}
        self._assets: dict[str, dict] = {}
        self._index_path = self.library_dir / "index.json"
        self._load_index()

    @classmethod
    def from_environment(cls) -> "CreatorMediaRuntime":
        return cls()

    def _headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        return headers

    def _json_request(self, method: str, path: str, payload: dict | None = None):
        headers = self._headers()
        body = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        request = Request(self.endpoint + path, data=body, headers=headers, method=method)
        try:
            with urlopen(request, timeout=self.timeout) as response:
                raw = response.read(16 * 1024 * 1024 + 1)
            if len(raw) > 16 * 1024 * 1024:
                raise RuntimeError("local image worker returned an oversized response")
            return json.loads(raw.decode("utf-8"))
        except HTTPError as exc:
            raise RuntimeError("local image worker returned HTTP " + str(exc.code)) from exc
        except (URLError, TimeoutError, OSError) as exc:
            raise RuntimeError("local image worker is unavailable") from exc
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RuntimeError("local image worker returned invalid JSON") from exc

    def _binary_request(self, path: str) -> tuple[bytes, str]:
        headers = {"Accept": "image/png,image/jpeg,image/webp,video/mp4,video/webm"}
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        try:
            with urlopen(Request(self.endpoint + path, headers=headers), timeout=max(self.timeout, 120.0)) as response:
                content_type = response.headers.get_content_type()
                data = response.read(512 * 1024 * 1024 + 1)
        except HTTPError as exc:
            raise RuntimeError("local worker could not return generated media (HTTP " + str(exc.code) + ")") from exc
        except (URLError, TimeoutError, OSError) as exc:
            raise RuntimeError("generated media could not be retrieved") from exc
        if len(data) > 512 * 1024 * 1024:
            raise RuntimeError("generated media exceeds the 512 MB limit")
        valid = (
            (content_type == "image/png" and data.startswith(b"\x89PNG\r\n\x1a\n"))
            or (content_type == "image/jpeg" and data.startswith(b"\xff\xd8\xff"))
            or (content_type == "image/webp" and data.startswith(b"RIFF") and data[8:12] == b"WEBP")
            or (content_type == "video/mp4" and data[4:8] == b"ftyp")
            or (content_type == "video/webm" and data.startswith(b"\x1a\x45\xdf\xa3"))
        )
        if not valid:
            raise RuntimeError("local worker did not return a valid PNG, JPEG, WebP, MP4, or WebM file")
        return data, content_type

    def _load_index(self) -> None:
        try:
            data = json.loads(self._index_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError, UnicodeDecodeError) as exc:
            raise RuntimeError("Creator Studio asset index is unreadable") from exc
        if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("assets"), list):
            raise RuntimeError("Creator Studio asset index has an unsupported format")
        for item in data["assets"]:
            if not isinstance(item, dict):
                continue
            asset_id, filename = item.get("asset_id"), item.get("filename")
            if (
                isinstance(asset_id, str) and len(asset_id) == 32
                and all(c in "0123456789abcdef" for c in asset_id)
                and isinstance(filename, str) and Path(filename).name == filename
            ):
                self._assets[asset_id] = item

    def _save_index(self) -> None:
        self.library_dir.mkdir(parents=True, exist_ok=True)
        temporary = self._index_path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(
            {"version": 1, "assets": list(self._assets.values())},
            indent=2, sort_keys=True,
        ), encoding="utf-8")
        temporary.replace(self._index_path)

    def _custom_workflow(self) -> dict | None:
        if self.workflow_path is None or not self.workflow_path.is_file():
            return None
        workflow = json.loads(self.workflow_path.read_text(encoding="utf-8"))
        if isinstance(workflow, dict) and isinstance(workflow.get("prompt"), dict):
            workflow = workflow["prompt"]
        if not isinstance(workflow, dict) or not workflow:
            raise RuntimeError("configured image workflow must be a ComfyUI API prompt object")
        return workflow

    @staticmethod
    def _replace_tokens(value, replacements):
        if isinstance(value, dict):
            return {key: CreatorMediaRuntime._replace_tokens(item, replacements) for key, item in value.items()}
        if isinstance(value, list):
            return [CreatorMediaRuntime._replace_tokens(item, replacements) for item in value]
        if isinstance(value, str) and value in replacements:
            return replacements[value]
        return value

    def _video_workflow(self) -> dict | None:
        if self.video_workflow_path is None or not self.video_workflow_path.is_file():
            return None
        workflow = json.loads(self.video_workflow_path.read_text(encoding="utf-8"))
        if isinstance(workflow, dict) and isinstance(workflow.get("prompt"), dict):
            workflow = workflow["prompt"]
        if not isinstance(workflow, dict) or not workflow:
            raise RuntimeError("configured video workflow must be a ComfyUI API prompt object")
        output_types = {"SaveVideo", "VHS_VideoCombine"}
        if not any(
            isinstance(node, dict) and node.get("class_type") in output_types
            for node in workflow.values()
        ):
            raise RuntimeError("video workflow must include a SaveVideo or VHS_VideoCombine output node")
        return workflow

    def _workflow_preflight(self, workflow: dict) -> tuple[bool, str]:
        """Validate local node availability and installed combo/model choices."""
        if not isinstance(workflow, dict) or not workflow:
            return False, "The configured workflow is empty."
        missing_nodes = []
        missing_inputs = []
        unavailable_choices = []
        hosted_nodes = []
        checked = 0
        for node_id, node in workflow.items():
            if not isinstance(node, dict) or not isinstance(node.get("class_type"), str):
                missing_nodes.append(str(node_id) + " (invalid node definition)")
                continue
            class_type = node["class_type"]
            try:
                response = self._json_request("GET", "/object_info/" + quote(class_type, safe=""))
            except RuntimeError:
                return False, "Could not inspect local worker node definitions."
            info = response.get(class_type) if isinstance(response, dict) else None
            if not isinstance(info, dict):
                missing_nodes.append(class_type)
                continue
            checked += 1
            if info.get("api_node") is True:
                hosted_nodes.append(class_type)
                continue
            schema = info.get("input", {})
            if not isinstance(schema, dict):
                schema = {}
            required = schema.get("required", {})
            optional = schema.get("optional", {})
            hidden = schema.get("hidden", {})
            if not isinstance(required, dict):
                required = {}
            if not isinstance(optional, dict):
                optional = {}
            if not isinstance(hidden, dict):
                hidden = {}
            provided = node.get("inputs", {})
            if not isinstance(provided, dict):
                missing_inputs.append(class_type + " (inputs must be an object)")
                continue
            for input_name in required:
                if input_name not in provided:
                    missing_inputs.append(class_type + "." + input_name)
            allowed_inputs = set(required) | set(optional) | set(hidden)
            for input_name, value in provided.items():
                if input_name not in allowed_inputs:
                    missing_inputs.append(class_type + "." + input_name + " (unknown input)")
                    continue
                if isinstance(value, (list, dict)):
                    continue
                specification = required.get(input_name, optional.get(input_name, []))
                choices = specification[0] if (
                    isinstance(specification, list) and specification
                    and isinstance(specification[0], list)
                ) else None
                if choices and value not in choices:
                    unavailable_choices.append(str(value))
        if missing_nodes:
            return False, "Worker is missing required nodes: " + ", ".join(sorted(set(missing_nodes))[:8])
        if hosted_nodes:
            return False, "Local workflow cannot use hosted API nodes: " + ", ".join(sorted(set(hosted_nodes))[:6])
        if missing_inputs:
            return False, "Workflow inputs do not match the installed node versions: " + ", ".join(sorted(set(missing_inputs))[:8])
        if unavailable_choices:
            return False, "Install the model or node choice required by this workflow: " + ", ".join(sorted(set(unavailable_choices))[:8])
        return True, "Local workflow preflight passed for " + str(checked) + " nodes."

    @staticmethod
    def _hardware_summary(stats: dict) -> dict:
        devices = stats.get("devices", []) if isinstance(stats, dict) else []
        hardware = []
        if isinstance(devices, list):
            for device in devices:
                if not isinstance(device, dict):
                    continue
                total = device.get("vram_total")
                free = device.get("vram_free")
                entry = {
                    "name": str(device.get("name") or device.get("type") or "Unknown device"),
                    "type": str(device.get("type") or "unknown"),
                }
                if isinstance(total, (int, float)) and total > 0:
                    entry["vram_total_gb"] = round(total / (1024 ** 3), 1)
                if isinstance(free, (int, float)) and free >= 0:
                    entry["vram_free_gb"] = round(free / (1024 ** 3), 1)
                hardware.append(entry)
        system = stats.get("system", {}) if isinstance(stats, dict) else {}
        if not isinstance(system, dict):
            system = {}
        ram_total = system.get("ram_total")
        return {
            "comfyui_version": str(system.get("comfyui_version") or ""),
            "pytorch_version": str(system.get("pytorch_version") or ""),
            "ram_total_gb": round(ram_total / (1024 ** 3), 1)
            if isinstance(ram_total, (int, float)) and ram_total > 0 else None,
            "devices": hardware,
        }

    def status(self) -> dict:
        try:
            stats = self._json_request("GET", "/system_stats")
            models = self._json_request("GET", "/models/checkpoints")
            if not isinstance(stats, dict) or not isinstance(models, list):
                raise RuntimeError("local media worker returned an invalid status")
            names = sorted({
                name if isinstance(name, str) else name.get("name")
                for name in models
                if (isinstance(name, str) and name.strip())
                or (isinstance(name, dict) and isinstance(name.get("name"), str) and name.get("name").strip())
            })
            custom = self._custom_workflow()
            selected = self.checkpoint or (names[0] if names else "")
            image_ready = bool(selected and selected in names)
            image_detail = "Image checkpoint is installed." if image_ready else "No configured image checkpoint is installed."
            if custom is not None:
                image_ready, image_detail = self._workflow_preflight(custom)
            choices = [{"value": name, "label": name} for name in names]
            if custom is not None:
                choices.insert(0, {"value": "__custom_workflow__", "label": "Configured custom workflow"})
            video_detail = "No configured ComfyUI video workflow is available."
            try:
                video_workflow = self._video_workflow()
                video_ready = False
                if video_workflow is not None:
                    video_ready, video_detail = self._workflow_preflight(video_workflow)
            except (RuntimeError, ValueError, OSError, json.JSONDecodeError):
                video_ready = False
                video_detail = "Configured video workflow is invalid or unreadable."
            hardware = self._hardware_summary(stats)
            return {
                "connected": True, "provider": "Coreless local media worker",
                "worker": "ComfyUI", "image_ready": image_ready, "image_models": names,
                "image_choices": choices,
                "selected_image_model": selected if selected in names else (
                    "__custom_workflow__" if custom is not None else ""
                ),
                "custom_workflow": custom is not None,
                "video_ready": video_ready, "video_detail": video_detail,
                "hardware": hardware,
                "detail": (
                    "Image and video generation are ready." if image_ready and video_ready else
                    image_detail if not image_ready else
                    "Image generation is ready; video workflow needs setup."
                ),
                "asset_count": len(self._assets),
            }
        except (RuntimeError, ValueError, OSError):
            return {
                "connected": False, "provider": "Coreless local media worker",
                "worker": "ComfyUI", "image_ready": False, "image_models": [],
                "image_choices": [], "selected_image_model": "", "custom_workflow": False,
                "video_ready": False, "video_detail": "The local media worker is unavailable.",
                "hardware": {"comfyui_version": "", "pytorch_version": "", "ram_total_gb": None, "devices": []},
                "detail": "Start the configured local image/video worker to connect Creator Studio.",
                "asset_count": len(self._assets),
            }

    @staticmethod
    def _default_workflow(prompt: str, negative_prompt: str, model: str, width: int,
                          height: int, steps: int, cfg: float, seed: int) -> dict:
        return {
            "1": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": model}},
            "2": {"class_type": "CLIPTextEncode", "inputs": {"text": prompt, "clip": ["1", 1]}},
            "3": {"class_type": "CLIPTextEncode", "inputs": {"text": negative_prompt, "clip": ["1", 1]}},
            "4": {"class_type": "EmptyLatentImage", "inputs": {"width": width, "height": height, "batch_size": 1}},
            "5": {"class_type": "KSampler", "inputs": {
                "seed": seed, "steps": steps, "cfg": cfg, "sampler_name": "dpmpp_2m",
                "scheduler": "karras", "denoise": 1.0, "model": ["1", 0],
                "positive": ["2", 0], "negative": ["3", 0], "latent_image": ["4", 0],
            }},
            "6": {"class_type": "VAEDecode", "inputs": {"samples": ["5", 0], "vae": ["1", 2]}},
            "7": {"class_type": "SaveImage", "inputs": {"filename_prefix": "coreless-creator", "images": ["6", 0]}},
        }

    def submit_image(
        self, *, prompt: str, model: str = "",
        negative_prompt: str = "blurry, low detail, distorted anatomy, artifacts, text, watermark",
        width: int = 1024, height: int = 1024, steps: int = 30, cfg: float = 6.5,
    ) -> dict:
        if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 5000:
            raise ValueError("prompt must contain 1 to 5000 characters")
        if not isinstance(negative_prompt, str) or len(negative_prompt) > 2000:
            raise ValueError("negative prompt must be 2000 characters or fewer")
        if any(not isinstance(v, int) or v < 512 or v > 1536 or v % 64 for v in (width, height)):
            raise ValueError("image dimensions must be multiples of 64 from 512 to 1536")
        if not isinstance(steps, int) or not 1 <= steps <= 80:
            raise ValueError("sampling steps must be from 1 to 80")
        if not isinstance(cfg, (int, float)) or not 1 <= float(cfg) <= 20:
            raise ValueError("CFG must be from 1 to 20")
        status = self.status()
        if not status["connected"] or not status["image_ready"]:
            raise RuntimeError(status["detail"])
        selected = model or status["selected_image_model"]
        custom = selected == "__custom_workflow__"
        seed = secrets.randbelow(2**63 - 1)
        if custom:
            base = self._custom_workflow()
            if base is None:
                raise RuntimeError("configured custom image workflow is unavailable")
            workflow = self._replace_tokens(base, {
                "__PROMPT__": prompt.strip(), "__NEGATIVE_PROMPT__": negative_prompt,
                "__MODEL__": self.checkpoint, "__WIDTH__": width, "__HEIGHT__": height,
                "__STEPS__": steps, "__CFG__": float(cfg), "__SEED__": seed,
            })
            model_label = "Configured custom workflow"
        else:
            if selected not in status["image_models"]:
                raise ValueError("selected image model is not installed in the local worker")
            workflow = self._default_workflow(
                prompt.strip(), negative_prompt, selected, width, height, steps, float(cfg), seed
            )
            model_label = selected
        response = self._json_request("POST", "/prompt", {
            "prompt": workflow, "client_id": "coreless-creator-studio",
        })
        prompt_id = response.get("prompt_id") if isinstance(response, dict) else None
        if not isinstance(prompt_id, str) or not prompt_id:
            details = response.get("node_errors") if isinstance(response, dict) else None
            raise RuntimeError("local image worker rejected the workflow: " + (str(details)[:400] if details else "no prompt ID returned"))
        job_id = uuid.uuid4().hex
        job = {
            "job_id": job_id, "prompt_id": prompt_id, "status": "queued",
            "created": datetime.now(timezone.utc).isoformat(), "prompt": prompt.strip(),
            "model": model_label, "width": width, "height": height, "steps": steps,
            "cfg": float(cfg), "seed": seed, "asset_id": None,
        }
        with self._lock:
            self._jobs[job_id] = job
        return {"job_id": job_id, "status": "queued", "seed": seed}

    def submit_video(
        self, *, prompt: str, negative_prompt: str = "flicker, jitter, warped motion, distorted anatomy, artifacts, text, watermark",
        width: int = 640, height: int = 360, frames: int = 81, fps: int = 16,
        steps: int = 30, cfg: float = 5.0,
    ) -> dict:
        if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 5000:
            raise ValueError("prompt must contain 1 to 5000 characters")
        if not isinstance(negative_prompt, str) or len(negative_prompt) > 2000:
            raise ValueError("negative prompt must be 2000 characters or fewer")
        if any(not isinstance(v, int) or v < 256 or v > 1536 or v % 16 for v in (width, height)):
            raise ValueError("video dimensions must be multiples of 16 from 256 to 1536")
        if not isinstance(frames, int) or not 9 <= frames <= 241:
            raise ValueError("video frame count must be from 9 to 241")
        if not isinstance(fps, int) or not 1 <= fps <= 60:
            raise ValueError("video frame rate must be from 1 to 60")
        if not isinstance(steps, int) or not 1 <= steps <= 100:
            raise ValueError("video sampling steps must be from 1 to 100")
        if not isinstance(cfg, (int, float)) or not 1 <= float(cfg) <= 20:
            raise ValueError("video CFG must be from 1 to 20")
        status = self.status()
        if not status["connected"]:
            raise RuntimeError(status["detail"])
        if not status["video_ready"]:
            raise RuntimeError(status["video_detail"])
        base = self._video_workflow()
        if base is None:
            raise RuntimeError("configured video workflow is unavailable")
        seed = secrets.randbelow(2**63 - 1)
        workflow = self._replace_tokens(base, {
            "__PROMPT__": prompt.strip(), "__NEGATIVE_PROMPT__": negative_prompt,
            "__MODEL__": self.video_model, "__WIDTH__": width, "__HEIGHT__": height,
            "__FRAMES__": frames, "__FPS__": fps, "__STEPS__": steps,
            "__CFG__": float(cfg), "__SEED__": seed,
            "__DURATION_SECONDS__": round((frames - 1) / fps, 3),
        })
        response = self._json_request("POST", "/prompt", {
            "prompt": workflow, "client_id": "coreless-creator-studio",
        })
        prompt_id = response.get("prompt_id") if isinstance(response, dict) else None
        if not isinstance(prompt_id, str) or not prompt_id:
            details = response.get("node_errors") if isinstance(response, dict) else None
            raise RuntimeError("local video worker rejected the workflow: " + (str(details)[:400] if details else "no prompt ID returned"))
        job_id = uuid.uuid4().hex
        job = {
            "job_id": job_id, "prompt_id": prompt_id, "status": "queued",
            "media_type": "video", "created": datetime.now(timezone.utc).isoformat(),
            "prompt": prompt.strip(), "model": self.video_model or "Configured video workflow",
            "width": width, "height": height, "frames": frames, "fps": fps,
            "duration_seconds": round((frames - 1) / fps, 3), "steps": steps,
            "cfg": float(cfg), "seed": seed, "asset_id": None,
        }
        with self._lock:
            self._jobs[job_id] = job
        return {"job_id": job_id, "status": "queued", "seed": seed}

    def get_job(self, job_id: str) -> dict | None:
        if not isinstance(job_id, str) or len(job_id) != 32 or any(c not in "0123456789abcdef" for c in job_id):
            return None
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            if job["status"] in ("completed", "failed"):
                return dict(job)
        media_type = job.get("media_type", "image")
        try:
            history = self._json_request("GET", "/history/" + quote(job["prompt_id"], safe=""))
            record = history.get(job["prompt_id"]) if isinstance(history, dict) else None
            if not isinstance(record, dict):
                return dict(job)
            outputs = record.get("outputs")
            media_info = None
            allowed_extensions = {".mp4", ".webm"} if media_type == "video" else {".png", ".jpg", ".jpeg", ".webp"}
            if isinstance(outputs, dict):
                for node in outputs.values():
                    if not isinstance(node, dict):
                        continue
                    for output_key in ("images", "gifs", "videos", "files"):
                        candidates = node.get(output_key)
                        if not isinstance(candidates, list):
                            continue
                        for candidate in candidates:
                            if not isinstance(candidate, dict):
                                continue
                            filename_value = candidate.get("filename")
                            if isinstance(filename_value, str) and Path(filename_value).suffix.lower() in allowed_extensions:
                                media_info = candidate
                                break
                        if media_info:
                            break
                    if media_info:
                        break
            if media_info:
                query = urlencode({
                    "filename": str(media_info.get("filename", "")),
                    "subfolder": str(media_info.get("subfolder", "")),
                    "type": str(media_info.get("type", "output")),
                })
                raw, content_type = self._binary_request("/view?" + query)
                extension = {
                    "image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp",
                    "video/mp4": ".mp4", "video/webm": ".webm",
                }[content_type]
                if media_type == "video" and not content_type.startswith("video/"):
                    raise RuntimeError("video workflow returned a non-video asset")
                if media_type == "image" and not content_type.startswith("image/"):
                    raise RuntimeError("image workflow returned a non-image asset")
                asset_id = uuid.uuid4().hex
                filename = asset_id + extension
                self.library_dir.mkdir(parents=True, exist_ok=True)
                (self.library_dir / filename).write_bytes(raw)
                now = datetime.now(timezone.utc).isoformat()
                asset = {
                    "asset_id": asset_id, "filename": filename, "content_type": content_type,
                    "media_type": media_type, "title": "Generated " + media_type,
                    "model": job["model"], "prompt": job["prompt"],
                    "width": job["width"], "height": job["height"], "seed": job["seed"], "created": now,
                }
                for key in ("frames", "fps", "duration_seconds"):
                    if key in job:
                        asset[key] = job[key]
                with self._lock:
                    self._assets[asset_id] = asset
                    self._save_index()
                    job["status"] = "completed"
                    job["asset_id"] = asset_id
                    job["completed"] = now
                    return dict(job)
            worker_status = record.get("status", {})
            status_name = worker_status.get("status_str") if isinstance(worker_status, dict) else None
            completed = isinstance(worker_status, dict) and worker_status.get("completed") is True
            if status_name == "error":
                with self._lock:
                    job["status"] = "failed"
                    job["error"] = "The local media worker reported a generation error."
                    return dict(job)
            if completed or status_name in ("success", "completed"):
                with self._lock:
                    job["status"] = "failed"
                    job["error"] = (
                        "The video workflow finished without a supported MP4 or WebM output."
                        if media_type == "video" else
                        "The image workflow finished without a supported image output."
                    )
                    return dict(job)
            with self._lock:
                job["status"] = "running"
                return dict(job)
        except (RuntimeError, OSError, ValueError):
            with self._lock:
                job["status"] = "failed"
                job["error"] = "Media generation failed while retrieving the worker result."
                return dict(job)

    def save_character_model(self, character_id: str, raw: bytes) -> dict:
        """Persist an Ara GLB model as a reusable Creator Studio character asset."""
        if not isinstance(character_id, str) or not character_id or len(character_id) > 64:
            raise ValueError("character_id must contain 1 to 64 characters")
        if any(not (char.isalnum() or char in "-_") for char in character_id):
            raise ValueError("character_id contains unsupported characters")
        if not isinstance(raw, bytes) or len(raw) < 20 or len(raw) > 64 * 1024 * 1024:
            raise ValueError("character model must be a GLB file between 20 bytes and 64 MB")
        if raw[:4] != b"glTF":
            raise ValueError("character model is not a binary glTF (GLB) file")
        version = int.from_bytes(raw[4:8], "little")
        declared_length = int.from_bytes(raw[8:12], "little")
        json_chunk_length = int.from_bytes(raw[12:16], "little")
        if (
            version != 2 or declared_length != len(raw)
            or raw[16:20] != b"JSON" or json_chunk_length < 2
            or 20 + json_chunk_length > len(raw)
        ):
            raise ValueError("character model has an invalid GLB 2.0 header or JSON chunk")
        try:
            json.loads(raw[20:20 + json_chunk_length].decode("utf-8").rstrip(" \t\r\n\0"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("character model contains an invalid GLB JSON chunk") from exc
        asset_id = uuid.uuid4().hex
        filename = asset_id + ".glb"
        self.library_dir.mkdir(parents=True, exist_ok=True)
        (self.library_dir / filename).write_bytes(raw)
        asset = {
            "asset_id": asset_id, "filename": filename,
            "content_type": "model/gltf-binary", "media_type": "character_model",
            "title": "Saved 3D character model", "character_id": character_id,
            "source": "Ara 3D Gen", "bytes": len(raw),
            "created": datetime.now(timezone.utc).isoformat(),
        }
        with self._lock:
            self._assets[asset_id] = asset
            self._save_index()
        return dict(asset)

    def list_assets(self) -> list[dict]:
        with self._lock:
            return [dict(item) for item in sorted(
                self._assets.values(), key=lambda item: item.get("created", ""), reverse=True
            )]

    def read_asset(self, asset_id: str) -> tuple[bytes, str, str] | None:
        if not isinstance(asset_id, str) or len(asset_id) != 32 or any(c not in "0123456789abcdef" for c in asset_id):
            return None
        with self._lock:
            item = self._assets.get(asset_id)
            if item is None:
                return None
            path = self.library_dir / item["filename"]
            if not path.is_file() or path.is_symlink():
                return None
            return path.read_bytes(), str(item["content_type"]), path.name

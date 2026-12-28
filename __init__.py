""" 
# SileroTTS plugin 

Plugin for offline Windows SAPI TTS

обрабатываются тэги в аргументах say:

'cache':0 - не сохранять в кэше

'beep':'путь к файлу' замена стандартного звука оповещения перед сообщением

'numb':1 - внутреннее преобразование чисел в строки


пример:

say('тест', 5, {'cache': 0,'numb':1,'beep':"./app/static/assets/sounds/tone3.mp3"})

Маршрутизация через args['target'] / args['destination']:
'SileroTTS' или 'SileroTTS:server' - воспроизведение на сервере (как без target)
'SileroTTS:<client_id>' - PCM 16 кГц mono только голосовому клиенту voice-worker
любая другая цель - вызов игнорируется

"""
import datetime
import hashlib
import os
import re
import shutil
import subprocess
import threading
import time
import wave
from urllib.parse import urlsplit

import numpy as np
import requests

from app.core.main.BasePlugin import BasePlugin
from app.core.lib.common import playSound, get_say_destination
from app.core.lib.object import getProperty, getHistoryAggregate
from app.core.lib.cache import getCacheDir, getFullFilename
from plugins.SileroTTS.forms.SettingForms import SettingsForm

try:
    from plugins.SileroTTS.number2word import all_num_to_text
except Exception:
    all_num_to_text = None

try:
    from plugins.SileroTTS.dictionary import my_dict
except Exception:
    my_dict = {}

DEFAULT_MODEL_ID = "v5_ru"
DEFAULT_SPEAKER = "xenia"
DEFAULT_SAMPLE_RATE = 48000
SILERO_MODEL_BASE_URL = "https://models.silero.ai/models/tts/ru"
DEFAULT_VOICE_WORKER_URL = "http://127.0.0.1:8765"
DEFAULT_VOICE_WORKER_TIMEOUT = 5.0
VOICE_WORKER_TIMEOUT_MIN = 0.5
VOICE_WORKER_TIMEOUT_MAX = 60.0
_CLIENT_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")


class SileroTTS(BasePlugin):

    def __init__(self, app):
        super().__init__(app, __name__)
        self.title = "SileroTTS"
        self.description = "Offline neural TTS Silero"
        self.category = "App"
        self.version = "0.1"
        self.author = "osysHome"
        self.actions = ["say"]
        self._synth_lock = threading.RLock()
        self._model = None
        self._model_key = None
        self._device = None

    def initialization(self):
        os.makedirs(os.path.join(getCacheDir(), self.name), exist_ok=True)

    # ---------- настройки ----------

    @staticmethod
    def _int_or(value, default):
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _parse_worker_timeout(value):
        try:
            timeout = float(value)
        except (TypeError, ValueError):
            return None
        if not (VOICE_WORKER_TIMEOUT_MIN <= timeout <= VOICE_WORKER_TIMEOUT_MAX):
            return None
        return timeout

    def _parse_sample_rate(self, value):
        rate = self._int_or(value, DEFAULT_SAMPLE_RATE)
        if rate not in (8000, 24000, 48000):
            self.logger.warning(
                "SileroTTS: некорректная частота %r — беру %s",
                value, DEFAULT_SAMPLE_RATE,
            )
            return DEFAULT_SAMPLE_RATE
        return rate

    def admin(self, request):
        settings = SettingsForm()
        if request.method == "GET":
            settings.put_enable.data = self.config.get("put_enable", 1)
            settings.auto_num2word.data = self.config.get("auto_num2word", 1)
            settings.propertyMinLevel.data = self.config.get("propertyMinLevel", "")
            settings.beep_file.data = self.config.get("beep_file", "")
            settings.model_id.data = self.config.get("model_id") or DEFAULT_MODEL_ID
            settings.speaker.data = self.config.get("speaker") or DEFAULT_SPEAKER
            settings.sample_rate.data = str(self._int_or(
                self.config.get("sample_rate"), DEFAULT_SAMPLE_RATE
            ))
            settings.device.data = self.config.get("device") or "cpu"
            settings.voice_worker_url.data = (
                self.config.get("voice_worker_url") or DEFAULT_VOICE_WORKER_URL
            )
            settings.voice_worker_token.data = ""
            timeout = self._parse_worker_timeout(self.config.get("voice_worker_timeout"))
            settings.voice_worker_timeout.data = str(
                timeout if timeout is not None else DEFAULT_VOICE_WORKER_TIMEOUT
            )
        else:
            if settings.validate_on_submit():
                self.config["put_enable"] = settings.put_enable.data
                self.config["auto_num2word"] = settings.auto_num2word.data
                self.config["propertyMinLevel"] = settings.propertyMinLevel.data
                self.config["beep_file"] = settings.beep_file.data
                self.config["model_id"] = (settings.model_id.data or DEFAULT_MODEL_ID).strip()
                self.config["speaker"] = (settings.speaker.data or DEFAULT_SPEAKER).strip()
                self.config["sample_rate"] = self._parse_sample_rate(settings.sample_rate.data)
                self.config["device"] = (
                    settings.device.data if settings.device.data in ("cpu", "cuda") else "cpu"
                )

                url = (settings.voice_worker_url.data or "").strip() or DEFAULT_VOICE_WORKER_URL
                parsed = urlsplit(url)
                if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
                    self.logger.warning(
                        "SileroTTS: некорректный voice_worker_url %r — сохранён прежний", url
                    )
                    url = self.config.get("voice_worker_url") or DEFAULT_VOICE_WORKER_URL
                self.config["voice_worker_url"] = url

                token = (settings.voice_worker_token.data or "").strip()
                if token:
                    self.config["voice_worker_token"] = token

                timeout = self._parse_worker_timeout(settings.voice_worker_timeout.data)
                if timeout is None:
                    timeout = self._parse_worker_timeout(self.config.get("voice_worker_timeout"))
                    if timeout is None:
                        timeout = DEFAULT_VOICE_WORKER_TIMEOUT
                    self.logger.warning(
                        "SileroTTS: некорректный timeout %r — сохранено прежнее значение %s",
                        settings.voice_worker_timeout.data, timeout,
                    )
                self.config["voice_worker_timeout"] = timeout
                self.saveConfig()

        return self.render("main_silero_tts.html", {"form": settings})

    # ---------- модель Silero ----------

    def _model_path(self):
        return os.path.join(getCacheDir(), self.name, "model", "model.pt")

    def _ensure_model_file(self, model_id):
        """Скачивает model.pt только если файла ещё нет или он пустой."""
        import torch

        model_path = self._model_path()
        model_dir = os.path.dirname(model_path)

        with self._synth_lock:
            os.makedirs(model_dir, exist_ok=True)

            if os.path.isfile(model_path) and os.path.getsize(model_path) > 0:
                return model_path

            url = f"{SILERO_MODEL_BASE_URL}/{model_id}.pt"
            tmp_path = f"{model_path}.{os.getpid()}.{threading.get_ident()}.tmp"
            self.logger.info("SileroTTS: скачиваю модель %s -> %s", url, model_path)

            try:
                if os.path.exists(tmp_path):
                    os.unlink(tmp_path)

                torch.hub.download_url_to_file(url, tmp_path, progress=False)

                if not os.path.isfile(tmp_path) or os.path.getsize(tmp_path) == 0:
                    raise RuntimeError("скачанный файл модели пуст")

                os.replace(tmp_path, model_path)
                self.logger.info("SileroTTS: модель сохранена в %s", model_path)
            finally:
                if os.path.exists(tmp_path):
                    try:
                        os.unlink(tmp_path)
                    except OSError:
                        pass

        return model_path

    def _ensure_model(self):
        model_id = str(self.config.get("model_id") or DEFAULT_MODEL_ID)
        requested_device = str(self.config.get("device") or "cpu").lower()
        model_path = self._model_path()
        key = (model_id, requested_device, model_path)

        if self._model is not None and self._model_key == key:
            return self._model

        import torch

        self._ensure_model_file(model_id)
        model = torch.package.PackageImporter(model_path).load_pickle("tts_models", "model")

        device_name = "cuda" if requested_device == "cuda" and torch.cuda.is_available() else "cpu"
        if requested_device == "cuda" and device_name != "cuda":
            self.logger.warning("SileroTTS: CUDA недоступна — использую CPU")

        device = torch.device(device_name)
        # У TTSModelMultiAcc_v3.to() возвращает None (меняет объект на месте),
        # поэтому нельзя присваивать результат обратно в model.
        moved = model.to(device)
        if moved is not None:
            model = moved

        self._model = model
        self._device = device
        self._model_key = key
        self.logger.info(
            "SileroTTS: модель %s загружена из %s на %s",
            model_id, model_path, device_name,
        )
        return model

    # ---------- подготовка текста и кэш ----------

    def _params(self):
        model_id = str(self.config.get("model_id") or DEFAULT_MODEL_ID)
        speaker = str(self.config.get("speaker") or DEFAULT_SPEAKER)
        rate = self._int_or(self.config.get("sample_rate"), DEFAULT_SAMPLE_RATE)
        if rate not in (8000, 24000, 48000):
            rate = DEFAULT_SAMPLE_RATE
        return model_id, speaker, rate

    def _prepare_text(self, message, args):
        text = (message or "").strip()
        if not text:
            return ""
        auto_num = self._int_or(self.config.get("auto_num2word", 1), 1)
        if auto_num == 1 or (isinstance(args, dict) and "numb" in args):
            if all_num_to_text is not None:
                text = all_num_to_text(text)
        for old, new in my_dict.items():
            text = text.replace(old, new)
        return re.sub(r"\s+", " ", text).strip()

    @staticmethod
    def _cache_disabled(args):
        return bool(
            isinstance(args, dict)
            and "cache" in args
            and str(args.get("cache")).lower() in ("0", "false", "no")
        )

    def _cache_dir(self, args):
        base = os.path.join(self.name, "TTS")
        return os.path.join(base, "del") if self._cache_disabled(args) else base

    # ---------- синтез ----------

    def _synthesize_wav(self, message, args=None):
        text = self._prepare_text(message, args)
        if not text:
            return None

        model_id, speaker, rate = self._params()
        raw = f"{model_id}|{speaker}|{rate}|{text}"
        digest = hashlib.md5(raw.encode("utf-8")).hexdigest()
        file_name = f"silero_{digest}.wav"
        path = getFullFilename(file_name, self._cache_dir(args), False)
        use_cache = not self._cache_disabled(args)

        with self._synth_lock:
            if use_cache and os.path.isfile(path) and os.path.getsize(path) > 0:
                return path

            tmp_path = None
            try:
                import torch
                model = self._ensure_model()
                with torch.no_grad():
                    audio = model.apply_tts(text=text, speaker=speaker, sample_rate=rate)

                if hasattr(audio, "detach"):
                    arr = audio.detach().cpu().numpy()
                else:
                    arr = np.asarray(audio)
                arr = np.asarray(arr, dtype=np.float32).reshape(-1)
                if arr.size == 0:
                    self.logger.error("SileroTTS: пустой результат синтеза")
                    return None

                pcm = (np.clip(arr, -1.0, 1.0) * 32767.0).astype("<i2")
                os.makedirs(os.path.dirname(path), exist_ok=True)
                tmp_path = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
                with wave.open(tmp_path, "wb") as wf:
                    wf.setnchannels(1)
                    wf.setsampwidth(2)
                    wf.setframerate(rate)
                    wf.writeframes(pcm.tobytes())
                os.replace(tmp_path, path)
                tmp_path = None
                self.logger.debug("SileroTTS: WAV в кэше %s", path)
                return path
            except Exception:
                self.logger.exception("SileroTTS: ошибка синтеза")
                return None
            finally:
                if tmp_path and os.path.exists(tmp_path):
                    try:
                        os.unlink(tmp_path)
                    except OSError:
                        pass

    def _synthesize_pcm16k(self, message, args=None):
        wav_path = self._synthesize_wav(message, args)
        if not wav_path:
            return None

        base = os.path.splitext(os.path.basename(wav_path))[0]
        pcm_name = base + "_16k_mono.pcm"
        pcm_path = getFullFilename(pcm_name, self._cache_dir(args), False)
        use_cache = not self._cache_disabled(args)

        with self._synth_lock:
            if use_cache and os.path.isfile(pcm_path) and os.path.getsize(pcm_path) > 0:
                return pcm_path

            tmp_path = None
            try:
                os.makedirs(os.path.dirname(pcm_path), exist_ok=True)
                tmp_path = f"{pcm_path}.{os.getpid()}.{threading.get_ident()}.tmp"
                ffmpeg = shutil.which("ffmpeg") or "ffmpeg"
                result = subprocess.run(
                    [
                        ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                        "-i", wav_path, "-vn", "-ac", "1", "-ar", "16000",
                        "-f", "s16le", tmp_path,
                    ],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    text=True, encoding="utf-8", errors="replace", timeout=60,
                )
                if (result.returncode != 0 or not os.path.isfile(tmp_path)
                        or os.path.getsize(tmp_path) == 0):
                    self.logger.error(
                        "SileroTTS: ffmpeg PCM error (%s): %s",
                        result.returncode, (result.stderr or "").strip()[:500],
                    )
                    return None
                os.replace(tmp_path, pcm_path)
                tmp_path = None
                return pcm_path
            except Exception:
                self.logger.exception("SileroTTS: ошибка конвертации в PCM")
                return None
            finally:
                if tmp_path and os.path.exists(tmp_path):
                    try:
                        os.unlink(tmp_path)
                    except OSError:
                        pass

    # ---------- маршрутизация и voice-worker ----------

    def _resolve_output_target(self, args):
        destination = get_say_destination(args)
        if not destination:
            return "server", None
        parts = re.split(r"[:/]", destination, maxsplit=1)
        plugin_name = parts[0].strip()
        client_id = parts[1].strip() if len(parts) > 1 else ""
        if plugin_name.lower() != self.name.lower():
            return "ignore", None
        if not client_id or client_id.lower() == "server":
            return "server", None
        if not _CLIENT_ID_RE.fullmatch(client_id):
            self.logger.warning(
                "SileroTTS: некорректный идентификатор клиента в target %r", destination
            )
            return "ignore", None
        return "device", client_id

    def _get_worker_settings(self):
        base_url = str(self.config.get("voice_worker_url") or DEFAULT_VOICE_WORKER_URL).strip()
        token = str(self.config.get("voice_worker_token") or "").strip()
        timeout = self._parse_worker_timeout(self.config.get("voice_worker_timeout"))
        if timeout is None:
            timeout = DEFAULT_VOICE_WORKER_TIMEOUT
        return base_url, token, timeout

    def _send_to_voice_worker(self, client_id, pcm_path):
        base_url, token, timeout = self._get_worker_settings()
        if not token:
            self.logger.error(
                "SileroTTS: voice_worker_token не задан — клиент '%s' не озвучен", client_id
            )
            return False

        parsed = urlsplit(base_url)
        if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
            self.logger.error("SileroTTS: некорректный voice_worker_url %r", base_url)
            return False

        url = base_url.rstrip("/") + "/internal/say"
        try:
            with open(pcm_path, "rb") as audio_file:
                response = requests.post(
                    url,
                    headers={"X-Voice-Token": token},
                    data={"client_id": client_id, "format": "pcm_s16le_16000_mono"},
                    files={"audio": ("speech.pcm", audio_file, "application/octet-stream")},
                    timeout=(min(1.0, timeout), timeout),
                )
        except (requests.RequestException, OSError) as ex:
            self.logger.error("SileroTTS: voice-worker недоступен (%s): %s", url, ex)
            return False

        if response.status_code in (200, 202):
            self.logger.info("SileroTTS: PCM отправлен клиенту '%s'", client_id)
            return True

        details = (response.text or "").strip().replace("\n", " ")[:300]
        if response.status_code == 403:
            self.logger.error("SileroTTS: voice-worker отклонил токен (403)")
        elif response.status_code in (404, 409):
            self.logger.warning(
                "SileroTTS: голосовой клиент '%s' не в сети или не найден (%s): %s",
                client_id, response.status_code, details,
            )
        else:
            self.logger.error(
                "SileroTTS: voice-worker вернул %s для клиента '%s': %s",
                response.status_code, client_id, details,
            )
        return False

    def _maybe_beep(self, args, level):
        if args and "beep" in args:
            beep_file = args.get("beep", "")
        else:
            beep_file = self.config.get("beep_file", "")
        if not (beep_file and os.path.isfile(beep_file) and os.path.getsize(beep_file) > 0):
            return
        dt_end = datetime.datetime.now()
        dt_start = dt_end - datetime.timedelta(seconds=20)
        count = getHistoryAggregate("SystemVar.LastSay", dt_start, dt_end, "count") or 0
        if count <= 1 or (args and "beep" in args):
            playSound(beep_file, level)
            time.sleep(1)

    def say(self, message, level=0, args=None):
        target_kind, client_id = self._resolve_output_target(args)
        if target_kind == "ignore":
            return

        property_min = self.config.get("propertyMinLevel", "")
        min_level = 0
        if property_min:
            value = getProperty(property_min)
            if value:
                try:
                    min_level = int(value)
                except (TypeError, ValueError):
                    min_level = 0
        if level < min_level:
            return

        if target_kind == "device":
            pcm_path = self._synthesize_pcm16k(message, args)
            if pcm_path:
                self._send_to_voice_worker(client_id, pcm_path)
            return

        wav_path = self._synthesize_wav(message, args)
        if not wav_path:
            return
        self._maybe_beep(args, level)
        playSound(wav_path, level)
		

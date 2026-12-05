"""Cross-platform audio capture and playback built on sounddevice."""

import queue
import threading
import numpy as np
import sounddevice as sd

from config import SAMPLE_RATE, CHANNELS, DTYPE, CHUNK_SIZE, OUTPUT_SAMPLE_RATE


def _compute_normalized_rms(audio_bytes: bytes, dtype=DTYPE) -> float:
    """Compute normalized RMS amplitude in [0.0, 1.0] from raw PCM bytes."""
    if not audio_bytes:
        return 0.0
    np_dtype = np.dtype(dtype)
    usable = (len(audio_bytes) // np_dtype.itemsize) * np_dtype.itemsize
    if usable == 0:
        return 0.0
    arr = np.frombuffer(audio_bytes[:usable], dtype=np_dtype)
    if arr.size == 0:
        return 0.0
    rms = float(np.sqrt(np.mean(arr.astype(np.float32) ** 2)))
    if np.issubdtype(np_dtype, np.integer):
        scale = float(abs(np.iinfo(np_dtype).min)) or 32768.0
    else:
        scale = 1.0
    return min(1.0, max(0.0, rms / scale))


def _smooth_level(current: float, target: float, attack: float = 0.7, decay: float = 0.65) -> float:
    """Smoothly track an audio level with fast attack and gentle decay to 0.0."""
    if target <= 0.0:
        next_val = current * decay
    elif target >= current:
        next_val = current + (target - current) * attack
    else:
        next_val = current * decay + target * (1.0 - decay)
    return 0.0 if next_val < 1e-4 else min(1.0, max(0.0, next_val))


def _resample_int16(
    data: bytes,
    src_rate: int,
    dst_rate: int,
    src_channels: int = 1,
    dst_channels: int = 1,
) -> bytes:
    """Convert int16 PCM bytes between sample rates and channel counts."""
    if not data or (src_rate == dst_rate and src_channels == dst_channels):
        return data

    usable_bytes = len(data) - (len(data) % 2)
    if usable_bytes == 0:
        return b""
    arr = np.frombuffer(data[:usable_bytes], dtype=np.int16)
    if arr.size == 0:
        return b""

    if src_channels > 1:
        usable = (arr.size // src_channels) * src_channels
        if usable == 0:
            return b""
        mono = arr[:usable].reshape(-1, src_channels).astype(np.float32).mean(axis=1)
    else:
        mono = arr.astype(np.float32)

    if src_rate != dst_rate and mono.size > 0:
        out_len = max(1, int(round(mono.size * dst_rate / src_rate)))
        x_old = np.linspace(0.0, 1.0, num=mono.size, endpoint=False)
        x_new = np.linspace(0.0, 1.0, num=out_len, endpoint=False)
        mono = np.interp(x_new, x_old, mono)

    out = np.clip(np.rint(mono), -32768, 32767).astype(np.int16)
    if dst_channels > 1:
        out = np.repeat(out[:, None], dst_channels, axis=1).reshape(-1)
    return out.tobytes()


def _query_device_defaults(device, kind: str) -> tuple[int | None, int]:
    """Safely inspect default sample rate and max channels for a PortAudio device."""
    try:
        info = sd.query_devices(device, kind=kind)
        if isinstance(info, dict):
            default_sr = info.get("default_samplerate")
            sr_int = int(round(float(default_sr))) if default_sr else None
            ch_key = "max_input_channels" if kind == "input" else "max_output_channels"
            max_ch = int(info.get(ch_key, 2) or 2)
            return sr_int, max_ch
    except Exception:
        pass
    return None, 2


def _open_stream_with_fallback(
    stream_cls,
    target_rate: int,
    target_channels: int,
    base_blocksize: int,
    device,
    callback,
    kind: str,
):
    """Open and start a sounddevice stream, falling back to device-native rate/channels."""
    default_sr, max_ch = _query_device_defaults(device, kind)
    rates = []
    for r in (target_rate, default_sr, 48000, 44100, 16000):
        if r and r > 0 and r not in rates:
            rates.append(r)

    channel_options = [target_channels]
    if target_channels == 1 and max_ch >= 2:
        channel_options.append(2)

    last_err = None
    for rate in rates:
        for ch in channel_options:
            blocksize = max(1, int(round(base_blocksize * rate / max(target_rate, 1))))
            kwargs = {
                "samplerate": rate,
                "channels": ch,
                "dtype": DTYPE,
                "blocksize": blocksize,
                "callback": callback,
            }
            if device is not None:
                kwargs["device"] = device
            stream = None
            try:
                stream = stream_cls(**kwargs)
                stream.start()
                return stream, rate, ch
            except Exception as exc:
                last_err = exc
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass

    if last_err is not None:
        raise last_err
    raise RuntimeError(f"Unable to open {kind} audio stream")


def list_input_devices() -> list[tuple[int | None, str]]:
    """Return available audio input devices as (device_id, display_name) tuples."""
    devices_out: list[tuple[int | None, str]] = [(None, "System Default")]
    try:
        raw_devices = sd.query_devices()
    except Exception:
        return devices_out

    try:
        hostapis = sd.query_hostapis()
    except Exception:
        hostapis = []

    seen_labels: set[str] = set()
    for idx, dev in enumerate(raw_devices):
        if not isinstance(dev, dict):
            continue
        if (dev.get("max_input_channels") or 0) <= 0:
            continue
        dev_index = dev.get("index", idx)
        name = str(dev.get("name", f"Device {dev_index}")).strip() or f"Device {dev_index}"
        hostapi_idx = dev.get("hostapi")
        hostapi_name = ""
        if (
            isinstance(hostapi_idx, int)
            and 0 <= hostapi_idx < len(hostapis)
            and isinstance(hostapis[hostapi_idx], dict)
        ):
            hostapi_name = str(hostapis[hostapi_idx].get("name", "")).strip()

        label = f"{name} [{hostapi_name}]" if (hostapi_name and len(hostapis) > 1) else name
        if label in seen_labels:
            label = f"{label} (#{dev_index})"
        seen_labels.add(label)
        devices_out.append((dev_index, label))
    return devices_out


def generate_chime(samplerate: int = OUTPUT_SAMPLE_RATE) -> bytes:
    """Generate a gentle two-tone notification chime as mono int16 PCM bytes."""
    notes = [(880.0, 0.11), (1174.66, 0.17)]  # A5 -> D6
    segments = []
    for freq, duration in notes:
        n_samples = max(1, int(samplerate * duration))
        t = np.linspace(0.0, duration, n_samples, endpoint=False)
        tone = np.sin(2.0 * np.pi * freq * t)
        fade = max(1, int(0.018 * samplerate))
        env = np.ones(n_samples, dtype=np.float64)
        fade_len = min(fade, n_samples // 2)
        if fade_len > 0:
            env[:fade_len] = np.linspace(0.0, 1.0, fade_len)
            env[-fade_len:] = np.linspace(1.0, 0.0, fade_len)
        segments.append(tone * env * 0.18 * 32767.0)
    combined = np.concatenate(segments)
    return np.clip(np.rint(combined), -32768, 32767).astype(np.int16).tobytes()


class AudioRecorder:
    """Captures microphone audio into a thread-safe queue at Gemini's input rate."""

    def __init__(self, device=None):
        self.device = device
        self.audio_queue = queue.Queue(maxsize=100)
        self.stream = None
        self._running = False
        self._lock = threading.Lock()
        self._level_lock = threading.Lock()
        self._input_level = 0.0
        self._device_samplerate = SAMPLE_RATE
        self._device_channels = CHANNELS

    def start(self):
        with self._lock:
            if self._running:
                return
            stream, rate, ch = _open_stream_with_fallback(
                sd.RawInputStream,
                target_rate=SAMPLE_RATE,
                target_channels=CHANNELS,
                base_blocksize=CHUNK_SIZE,
                device=self.device,
                callback=self._callback,
                kind="input",
            )
            self.stream = stream
            self._device_samplerate = rate
            self._device_channels = ch
            self._running = True

    def _callback(self, indata, frames, time, status):
        if status:
            print(f"Recorder status: {status}", flush=True)
        audio_bytes = bytes(indata)
        src_rate = self._device_samplerate
        src_ch = self._device_channels
        if src_rate != SAMPLE_RATE or src_ch != CHANNELS:
            audio_bytes = _resample_int16(
                audio_bytes,
                src_rate,
                SAMPLE_RATE,
                src_ch,
                CHANNELS,
            )
        target_level = _compute_normalized_rms(audio_bytes, DTYPE)
        with self._level_lock:
            self._input_level = _smooth_level(self._input_level, target_level)
        if not audio_bytes:
            return
        try:
            self.audio_queue.put_nowait(audio_bytes)
        except queue.Full:
            try:
                self.audio_queue.get_nowait()
                self.audio_queue.put_nowait(audio_bytes)
            except queue.Empty:
                pass

    def get_input_level(self) -> float:
        """Return the smoothed normalized microphone RMS level in [0.0, 1.0]."""
        with self._level_lock:
            return self._input_level

    def clear(self):
        """Discard any buffered audio chunks and reset input level."""
        while not self.audio_queue.empty():
            try:
                self.audio_queue.get_nowait()
            except queue.Empty:
                break
        with self._level_lock:
            self._input_level = 0.0

    def set_device(self, device):
        """Switch input device cleanly, restarting the stream if currently active."""
        with self._lock:
            previous_device = self.device
            was_running = self._running
            self._stop_locked()
            self.device = device
            if not was_running:
                return
            try:
                stream, rate, ch = _open_stream_with_fallback(
                    sd.RawInputStream,
                    target_rate=SAMPLE_RATE,
                    target_channels=CHANNELS,
                    base_blocksize=CHUNK_SIZE,
                    device=self.device,
                    callback=self._callback,
                    kind="input",
                )
                self.stream = stream
                self._device_samplerate = rate
                self._device_channels = ch
                self._running = True
            except Exception:
                # Attempt to restore previous device so capture doesn't stay dead.
                self.device = previous_device
                try:
                    stream, rate, ch = _open_stream_with_fallback(
                        sd.RawInputStream,
                        target_rate=SAMPLE_RATE,
                        target_channels=CHANNELS,
                        base_blocksize=CHUNK_SIZE,
                        device=self.device,
                        callback=self._callback,
                        kind="input",
                    )
                    self.stream = stream
                    self._device_samplerate = rate
                    self._device_channels = ch
                    self._running = True
                except Exception:
                    pass
                raise

    def _stop_locked(self):
        if self.stream is not None:
            try:
                self.stream.stop()
            except Exception:
                pass
            try:
                self.stream.close()
            except Exception:
                pass
            self.stream = None
        self._running = False
        self.clear()

    def stop(self):
        with self._lock:
            self._stop_locked()

    def get_chunk(self, timeout=0.1):
        try:
            if timeout is not None and timeout <= 0:
                return self.audio_queue.get_nowait()
            return self.audio_queue.get(timeout=timeout)
        except queue.Empty:
            return None


class AudioPlayer:
    """Plays Gemini's PCM audio output via a thread-safe playback queue."""

    def __init__(self, samplerate=OUTPUT_SAMPLE_RATE, device=None):
        self.samplerate = samplerate
        self.device = device
        self.playback_queue = queue.Queue()
        self.stream = None
        self._buffer = bytearray()
        self._lock = threading.Lock()
        self._stream_lock = threading.Lock()
        self._running = False
        self._last_play_time = 0.0
        self._output_level = 0.0
        self._device_samplerate = samplerate
        self._device_channels = CHANNELS

    def start(self):
        with self._stream_lock:
            if self._running:
                return
            stream, rate, ch = _open_stream_with_fallback(
                sd.RawOutputStream,
                target_rate=self.samplerate,
                target_channels=CHANNELS,
                base_blocksize=CHUNK_SIZE,
                device=self.device,
                callback=self._callback,
                kind="output",
            )
            self.stream = stream
            self._device_samplerate = rate
            self._device_channels = ch
            self._running = True

    def _callback(self, outdata, frames, time, status):
        if status:
            print(f"Player status: {status}", flush=True)

        with self._lock:
            channels = self._device_channels
            bytes_needed = frames * channels * np.dtype(DTYPE).itemsize
            while not self.playback_queue.empty():
                try:
                    chunk = self.playback_queue.get_nowait()
                    self._buffer.extend(chunk)
                except queue.Empty:
                    break

            if len(self._buffer) >= bytes_needed:
                active_bytes = bytes(self._buffer[:bytes_needed])
                del self._buffer[:bytes_needed]
                data = active_bytes
                self._last_play_time = getattr(time, "currentTime", 0.0)
            else:
                active_bytes = bytes(self._buffer)
                data = active_bytes + b"\x00" * (bytes_needed - len(active_bytes))
                self._buffer.clear()

            target_level = _compute_normalized_rms(active_bytes, DTYPE)
            self._output_level = _smooth_level(self._output_level, target_level)

        if isinstance(outdata, np.ndarray):
            outdata[:] = np.frombuffer(data, dtype=DTYPE).reshape(-1, channels)
        else:
            outdata[:] = data

    def get_output_level(self) -> float:
        """Return the smoothed normalized playback RMS level in [0.0, 1.0]."""
        with self._lock:
            return self._output_level

    def enqueue(self, audio_bytes):
        if not audio_bytes:
            return
        dst_rate = self._device_samplerate
        dst_ch = self._device_channels
        if dst_rate != self.samplerate or dst_ch != CHANNELS:
            audio_bytes = _resample_int16(
                audio_bytes,
                self.samplerate,
                dst_rate,
                CHANNELS,
                dst_ch,
            )
        if not audio_bytes:
            return
        try:
            self.playback_queue.put_nowait(audio_bytes)
        except queue.Full:
            pass

    def clear(self):
        with self._lock:
            self._buffer.clear()
            while not self.playback_queue.empty():
                try:
                    self.playback_queue.get_nowait()
                except queue.Empty:
                    break
            self._output_level = 0.0

    def is_playing(self):
        with self._lock:
            return (not self.playback_queue.empty()) or (len(self._buffer) > 0)

    def stop(self):
        with self._stream_lock:
            if self.stream is not None:
                try:
                    self.stream.stop()
                except Exception:
                    pass
                try:
                    self.stream.close()
                except Exception:
                    pass
                self.stream = None
            self._running = False
        self.clear()

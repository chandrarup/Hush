"""Platform-neutral default configuration for a new VoiceFlow installation."""


DEFAULT_CONFIG = {
    "hotkey": {"key": "ctrl_l"},
    "asr": {
        "engine": "auto",
        "model": "",
        "language": "en",
        "compute_type_gpu": "float16",
        "compute_type_cpu": "int8",
    },
    "llm": {
        "docker_llm_url": "http://localhost:12434/engines/llama.cpp/v1",
        "docker_llm_model": "",
        "ollama_model": "llama3.2:3b",
        "ollama_base_url": "http://localhost:11434",
        "temperature": 0.1,
        "max_tokens": 500,
        "cleanup_level": "light",
    },
    "injection": {
        "method": "auto",
        # Type the transcript while the hotkey is held, then swap in the
        # cleaned text. Set to False to insert only the final text.
        "live": True,
    },
    "cloud": {
        "base_url": "",
        "token": "",
        "account_mode": False,
        "client_id": "",
        "connect_timeout_seconds": 5,
        "final_timeout_seconds": 90,
        # The server must accept s16le before desktops switch to it.
        "wire_encoding": "s16le",
    },
    # Cloud server ASR. Each key can be overridden by the HUSH_* variable named
    # in voiceflow.config.cloud_asr so GKE can switch backends without a rebuild.
    "cloud_asr": {
        "backend": "whisper",  # whisper | gemini-live
        "gemini_model": "gemini-3.5-transcribe-live",
        "gemini_location": "global",
        "gemini_prewarm": True,
        "cleanup_timeout_seconds": 2.5,
        "cleanup_provider": "local",  # local (Docker LLM / Ollama) | gemini
        "cleanup_model": "gemini-3.5-flash-lite",
    },
    "ui": {
        "show_notification": True,
        "notification_duration": 3,
        "dashboard_port": 57327,
    },
}

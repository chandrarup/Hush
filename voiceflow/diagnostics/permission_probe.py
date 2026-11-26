"""Read macOS authorization in a fresh app process without requesting access."""

import json


def main() -> None:
    from voiceflow.platform.backends.macos import tcc

    print(json.dumps({
        "microphone": tcc.is_microphone_authorized(),
        "input_monitoring": tcc.is_input_monitoring_trusted(),
        "accessibility": tcc.is_accessibility_trusted(),
    }))

#!/usr/bin/env python3
import argparse
import shutil
import subprocess
import tempfile
from pathlib import Path

WRAPPER_HEADERS = (
    "esphome/core/helpers.h",
    "esphome/core/log.h",
    "esphome/core/component.h",
    "esphome/core/automation.h",
    "esphome/components/audio/audio.h",
    "esphome/components/microphone/microphone_source.h",
    "esphome/components/speaker/speaker.h",
    "freertos/FreeRTOS.h",
    "freertos/semphr.h",
    "freertos/task.h",
    "esp_websocket_client.h",
    "esp_event.h",
    "esp_heap_caps.h",
)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--sanitize", action="store_true")
    args = parser.parse_args()

    compiler = shutil.which("g++")
    if compiler is None:
        raise SystemExit("g++ is required for the va_bridge host tests")

    host_dir = Path(__file__).resolve().parent
    repo = host_dir.parents[2]
    component = repo / "firmware" / "components" / "va_bridge"

    with tempfile.TemporaryDirectory(prefix="va-bridge-host-") as tmp:
        temp = Path(tmp)
        stubs = temp / "stubs"
        stubs.mkdir()
        shutil.copyfile(host_dir / "stub_common.h", stubs / "stub_common.h")
        for name in WRAPPER_HEADERS:
            header = stubs / name
            header.parent.mkdir(parents=True, exist_ok=True)
            header.write_text('#pragma once\n#include "stub_common.h"\n')

        binary = temp / "test_playback"
        command = [
            compiler,
            "-std=gnu++17",
            "-Wall",
            "-Wextra",
            "-Werror",
        ]
        if args.sanitize:
            command += [
                "-fsanitize=address,undefined",
                "-fno-omit-frame-pointer",
            ]
        command += [
            f"-I{stubs}",
            f"-I{component}",
            str(host_dir / "test_playback.cpp"),
            "-o",
            str(binary),
        ]
        subprocess.run(command, cwd=repo, check=True)
        subprocess.run([str(binary)], cwd=repo, check=True)


if __name__ == "__main__":
    main()

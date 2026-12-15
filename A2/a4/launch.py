"""Report the retirement of the historical A4 CSV integration profile."""

from launch import LEGACY_GATEWAY_MESSAGE


def enable_progress(env):
    raise RuntimeError(LEGACY_GATEWAY_MESSAGE)


def build_environment(state, args, token, *, telemetry=False):
    raise RuntimeError(LEGACY_GATEWAY_MESSAGE)


if __name__ == "__main__":
    raise SystemExit(LEGACY_GATEWAY_MESSAGE)

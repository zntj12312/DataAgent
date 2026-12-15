"""Report the retirement of the historical A3 CSV analysis profile."""

from launch import LEGACY_GATEWAY_MESSAGE


def environment(state, args, token):
    raise RuntimeError(LEGACY_GATEWAY_MESSAGE)


if __name__ == "__main__":
    raise SystemExit(LEGACY_GATEWAY_MESSAGE)

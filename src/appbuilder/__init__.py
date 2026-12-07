"""appbuilder: a terminal app builder on deepagents."""


def main() -> int:
    from .cli import main as _main

    return _main()

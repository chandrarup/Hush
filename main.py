"""Compatibility entry point for the packaged Hush application."""

import sys


if __name__ == "__main__":
    if sys.argv[1:] == ["--permission-probe"]:
        from voiceflow.diagnostics.permission_probe import main
    else:
        from voiceflow.app.main import main
    main()

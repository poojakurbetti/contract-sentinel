"""``python -m contractsentinel`` runs the same CLI as the ``contractsentinel`` command."""

from __future__ import annotations

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())

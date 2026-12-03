# -*- coding: utf-8 -*-
"""
Archiveur YouTube FR : point d'entrée (raccourci du bureau).

  ytfr_core.py  moteur d'archivage, indépendant de l'interface
  ytfr_gui.py   interface Fluent (PySide6 + PySide6-Fluent-Widgets)
"""

import os
import sys
from pathlib import Path

# pythonw n'a pas de console : certaines bibliothèques écrivent quand même sur stdout.
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")

sys.path.insert(0, str(Path(__file__).resolve().parent))


def _gui_missing(err):
    msg = ("L'interface de l'Archiveur YouTube FR a besoin de PySide6 et PySide6-Fluent-Widgets.\n\n"
           "Relancez installer.bat pour les installer.\n\n(Détail : %s)" % err)
    try:
        import tkinter
        from tkinter import messagebox
        root = tkinter.Tk()
        root.withdraw()
        messagebox.showerror("Archiveur YouTube FR", msg)
        root.destroy()
    except Exception:
        print(msg, file=sys.stderr)
    return 1


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] in ("--probe-cuda", "--transcribe-gpu"):
        import ytfr_core                  # compatibilité : ces modes vivent désormais dans ytfr_core.py
        if sys.argv[1] == "--probe-cuda":
            ytfr_core._child_probe()
        elif len(sys.argv) > 4:
            ytfr_core._child_transcribe(*sys.argv[2:5])
    else:
        try:
            import PySide6, qfluentwidgets  # noqa: F401  (vérification seulement)
        except ImportError as e:
            sys.exit(_gui_missing(e))
        import ytfr_gui
        sys.exit(ytfr_gui.main())

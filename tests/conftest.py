"""Shared test setup.

The real tkinter is used when it is installed, so the GUI tests can build the
actual window (under Xvfb in CI). Where tkinter is missing, a small stand-in is
installed so modules that import it still load; tests that need a real window
skip themselves in that case.
"""

import sys
import types

try:
    import tkinter  # noqa: F401
    from tkinter import filedialog, messagebox, simpledialog, ttk  # noqa: F401

    HAVE_TKINTER = True
except ImportError:  # pragma: no cover - only where tkinter isn't installed
    HAVE_TKINTER = False

    _tkinter = types.ModuleType("tkinter")

    class _TclError(Exception):
        pass

    _tkinter.TclError = _TclError
    _tkinter.END = "end"
    _tkinter.Tk = lambda *args, **kwargs: types.SimpleNamespace(withdraw=lambda: None, destroy=lambda: None)
    sys.modules["tkinter"] = _tkinter

    def _stub_module(name, **functions):
        module = types.ModuleType(f"tkinter.{name}")
        for function_name, function in functions.items():
            setattr(module, function_name, function)
        setattr(_tkinter, name, module)
        sys.modules[f"tkinter.{name}"] = module

    _noop = lambda *args, **kwargs: None
    _stub_module("messagebox", showinfo=_noop, showerror=_noop, showwarning=_noop)
    _stub_module("simpledialog", askinteger=_noop, askstring=_noop)
    _stub_module("filedialog", askdirectory=_noop)
    _stub_module("ttk")

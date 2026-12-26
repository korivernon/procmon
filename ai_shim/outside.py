# Run at the start of every Python on this Mac that procmon's .pth file is in (tripwire.install_watch), for scripts
# procmon didn't start: their AI calls count toward the daily limit and stop with it. Costs nothing until a script
# imports an HTTP library, and says nothing until it calls an AI provider. It must never break the script.
import sys


class _Watch:
    NAMES = ("httpx", "httpx2", "requests", "aiohttp")

    def find_spec(self, name, path=None, target=None):
        if name not in self.NAMES:
            return None
        try:
            sys.meta_path.remove(self)
        except ValueError:
            return None
        try:
            import importlib.util
            import os
            line = " ".join(getattr(sys, "orig_argv", None) or sys.argv)
            if "procmon_ai_shim" in sys.modules or "_procmon_outside_shim" in sys.modules or os.environ.get("PROCMON_AI_PROJECT") or "procmon.app" in line:
                return None                 # procmon started it, or it is procmon
            spec = importlib.util.spec_from_file_location("_procmon_outside_shim",
                                                          os.path.join(os.path.dirname(_HERE), "procmon_ai_shim.py"))
            shim = importlib.util.module_from_spec(spec)
            sys.modules["_procmon_outside_shim"] = shim
            spec.loader.exec_module(shim)
            script = sys.argv[0] if sys.argv and sys.argv[0] not in ("", "-c", "-") else ""
            shim.install({"script": os.path.basename(script) or "typed-in code", "path": os.path.abspath(script) if script else "",
                          "cwd": os.getcwd(), "prefix": sys.prefix})
            return importlib.util.find_spec(name)
        except Exception:
            return None


if not any(type(f).__name__ == "_Watch" for f in sys.meta_path):         # some venvs read their .pth files twice
    sys.meta_path.insert(0, _Watch())

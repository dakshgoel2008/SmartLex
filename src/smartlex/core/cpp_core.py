import subprocess
import sys
from pathlib import Path

from smartlex.core.logger import setup_logger

logger = setup_logger(__name__)


def _load_cpp_core():
    """
    Loads the compiled C++20 extension `_smartlex_core`.
    If not yet built in a fresh developer checkout, compiles it automatically.
    """
    try:
        from smartlex.core import _smartlex_core
        return _smartlex_core
    except ImportError:
        repo_root = Path(__file__).resolve().parents[3]
        setup_py = repo_root / "setup.py"
        if setup_py.exists():
            logger.info("Building C++20 _smartlex_core extension module...")
            subprocess.check_call(
                [sys.executable, str(setup_py), "build_ext", "--inplace"],
                cwd=str(repo_root),
            )
            from smartlex.core import _smartlex_core
            return _smartlex_core
        raise


core = _load_cpp_core()

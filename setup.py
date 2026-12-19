import os
import re
import sys
import sysconfig
from pathlib import Path

from setuptools import Extension, find_packages, setup

extra_compile_args = ["-std=c++20", "-O3", "-Wall", "-Wextra"]
if sys.platform == "win32":
    extra_compile_args = ["/std:c++20", "/O2", "/EHsc"]


def _version_tuple(version):
    return tuple(int(part) for part in version.split(".") if part.isdigit())


# std::filesystem needs macOS 10.15+, but some Python builds (e.g. python.org 3.10) target 10.9.
if sys.platform == "darwin":
    target = os.environ.get("MACOSX_DEPLOYMENT_TARGET") or sysconfig.get_config_var("MACOSX_DEPLOYMENT_TARGET") or ""
    if not target or _version_tuple(target) < (10, 15):
        os.environ["MACOSX_DEPLOYMENT_TARGET"] = "10.15"

smartlex_core_ext = Extension(
    name="smartlex.core._smartlex_core",
    sources=[
        "cpp/src/tokenizer.cpp",
        "cpp/src/inverted_index.cpp",
        "cpp/src/scanner.cpp",
        "cpp/bindings/py_smartlex_core.cpp",
    ],
    depends=[
        "cpp/include/smartlex/varint.hpp",
        "cpp/include/smartlex/tokenizer.hpp",
        "cpp/include/smartlex/inverted_index.hpp",
        "cpp/include/smartlex/scanner.hpp",
    ],
    include_dirs=["cpp/include"],
    language="c++",
    extra_compile_args=extra_compile_args,
)


def _pypi_readme():
    """PyPI cannot play the demo video, so its page shows screenshots instead."""
    images = "https://raw.githubusercontent.com/dakshgoel2008/SmartLex/main/images"
    results = f"![SmartLex finding two words in code, notes, a spreadsheet and a photo]({images}/search_results.png)"
    others = (
        f"![Finding a receipt by the words printed on it]({images}/image_search.png)\n\n"
        f"![Finding words spoken 23 seconds into a recording]({images}/speech_search.png)\n\n"
    )
    text = (Path(__file__).parent / "readme.md").read_text(encoding="utf-8")
    text, videos = re.subn(r"<!-- video -->.*?<!-- /video -->", results, text, flags=re.DOTALL)
    if videos != 1 or text.count("## Install\n") != 1:
        raise SystemExit("readme.md needs its video markers and an Install heading")
    return text.replace("## Install\n", others + "## Install\n")


if __name__ == "__main__":
    setup(
        long_description=_pypi_readme(),
        long_description_content_type="text/markdown",
        package_dir={"": "src"},
        packages=find_packages(where="src"),
        ext_modules=[smartlex_core_ext],
    )

"""Apply and verify the narrow correction required by verified HiGHS source."""

import ctypes
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile


FIX = "highs-1.11-integer-substitution-bounds-1"
ORIGINAL_SHA256 = "5eed74bf50d417f12aac651bd90304b1ed7fadff5b36e6353de5ae43f219bad6"
PATCHED_SHA256 = "952ed2118c6deaadc806762d1e4405a207ee6e9631a706eed52b3d5d61fbaa0f"
# A correction is only applied to a byte-for-byte recognized source.
ORIGINAL_112 = "54b16a4e0a4b4e480aa0d5839c1b5668495693ddad96de9121930de1dee9d6b0"
PATCHED_112 = "debc42dd12ebfa7ffe9362dfa82253a7b487acc58a211309bd8ec38a1ca17d7d"


def corrections():
    return {ORIGINAL_SHA256: PATCHED_SHA256, ORIGINAL_112: PATCHED_112}


def receipt(code, library):
    fix = FIX if code == PATCHED_SHA256 else "highs-1.12-integer-substitution-bounds-1"
    return {"fix": fix, "source_sha256": code, "library_sha256": library}


PATCH_BEFORE = b"""                  transformColumn(postsolve_stack, x1, d, b);
                }
              }

              intScale /= d;
"""
PATCH_AFTER = b"""                  transformColumn(postsolve_stack, x1, d, b);
                }
              }

              // Integer substitution can round the transformed bounds past
              // each other. Detect the empty domain before another row
              // reduction fixes the column and removes the evidence.
              if (model->col_lower_[x1] >
                  model->col_upper_[x1] + primal_feastol)
                return Result::kPrimalInfeasible;

              intScale /= d;
"""


class NativeFixError(ValueError):
    pass


def digest(path):
    result = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            result.update(chunk)
    return result.hexdigest()


def paths(source):
    build = Path(source) / "build"
    return (build / "_deps/highs-src/highs/presolve/HPresolve.cpp",
            build / "lib/libhighs.so", build / "orcas-native-fixes.json")


def fixed_library_ready(source):
    _, library, stamp = paths(source)
    try:
        data = json.loads(stamp.read_text())
        code = data.get("source_sha256") if isinstance(data, dict) else None
        return code in corrections().values() and data == receipt(code, digest(library))
    except (OSError, ValueError, TypeError):
        return False


def atomic_write(path, contents, mode=0o644):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as output:
            temporary = Path(output.name)
            output.write(contents)
            output.flush()
            os.fsync(output.fileno())
        temporary.chmod(mode)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def prepare_highs_fix(source):
    """Accept only reviewed source or this exact already-applied correction."""
    target, _, _ = paths(source)
    if not target.is_file():
        raise NativeFixError("HiGHS needs its integer-bound correction, but this dependency "
                             "archive has no buildable HiGHS source. The archive was preserved. "
                             "Use a corrected native archive or rebuild the selected dependencies "
                             "with install.py; see docs/install.md.")
    actual = digest(target)
    if actual in corrections().values():
        return False
    if actual not in corrections():
        raise NativeFixError("HiGHS HPresolve.cpp differs from the reviewed upstream sources and "
                             "the ORCAS correction; leaving it unchanged.")
    original = target.read_bytes()
    if original.count(PATCH_BEFORE) != 1:
        raise NativeFixError("Pinned HiGHS correction context did not match; source unchanged.")
    corrected = original.replace(PATCH_BEFORE, PATCH_AFTER, 1)
    if hashlib.sha256(corrected).hexdigest() != corrections()[actual]:
        raise NativeFixError("HiGHS correction checksum did not match; source unchanged.")
    atomic_write(target, corrected, target.stat().st_mode & 0o777)
    return True


def verify_library(library):
    """Exercise the omitted empty-domain check in a fresh native process."""
    native = ctypes.CDLL(str(Path(library).resolve()))
    native.Highs_version.restype = ctypes.c_char_p
    if native.Highs_version() not in (b"1.11.0", b"1.12.0"):
        raise NativeFixError("Unexpected HiGHS version for native verification")
    native.Highs_create.restype = ctypes.c_void_p
    handle = native.Highs_create()
    if not handle:
        raise NativeFixError("Cannot create the HiGHS verification model")
    native.Highs_destroy.argtypes = [ctypes.c_void_p]
    try:
        native.Highs_getSizeofHighsInt.argtypes = [ctypes.c_void_p]
        width = native.Highs_getSizeofHighsInt(handle)
        if width not in (4, 8):
            raise NativeFixError("Unsupported HiGHS integer width")
        integer = ctypes.c_int32 if width == 4 else ctypes.c_int64
        real = ctypes.c_double
        pointer = ctypes.POINTER
        for name, arguments in (
                ("Highs_setBoolOptionValue", [ctypes.c_void_p, ctypes.c_char_p, integer]),
                ("Highs_setIntOptionValue", [ctypes.c_void_p, ctypes.c_char_p, integer]),
                ("Highs_passMip", [ctypes.c_void_p, integer, integer, integer, integer, integer,
                                   real, pointer(real), pointer(real), pointer(real), pointer(real),
                                   pointer(real), pointer(integer), pointer(integer), pointer(real),
                                   pointer(integer)]),
                ("Highs_run", [ctypes.c_void_p]),
                ("Highs_getModelStatus", [ctypes.c_void_p])):
            function = getattr(native, name)
            function.argtypes = arguments
            function.restype = integer
        if (native.Highs_setBoolOptionValue(handle, b"output_flag", 0) != 0 or
                native.Highs_setIntOptionValue(handle, b"threads", 1) != 0):
            raise NativeFixError("HiGHS rejected verification settings")
        passed = native.Highs_passMip(
            handle, 4, 1, 3, 2, -1, 0,
            (real * 4)(16, -17, 21, 12), (real * 4)(0, 0, 0, 0), (real * 4)(1, 1, 1, 1),
            (real * 1)(1), (real * 1)(1), (integer * 2)(0, 3),
            (integer * 3)(0, 2, 3), (real * 3)(4, -4, 3), (integer * 4)(1, 1, 1, 1))
        if passed != 0 or native.Highs_run(handle) != 0 or native.Highs_getModelStatus(handle) != 8:
            raise NativeFixError("HiGHS integer-bound verification failed; no correction stamp saved")
    finally:
        native.Highs_destroy(handle)


def record_fixed_build(source):
    target, library, stamp = paths(source)
    code = digest(target) if target.is_file() else None
    if code not in corrections().values():
        raise NativeFixError("Cannot verify a HiGHS build without the exact corrected source")
    before = digest(library)
    checked = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), "--verify-library", str(library.resolve())],
        capture_output=True, text=True, timeout=30)
    if checked.returncode:
        detail = (checked.stderr or checked.stdout).strip()
        raise NativeFixError("Built HiGHS did not pass integer-bound verification" +
                             (": " + detail if detail else f" (exit {checked.returncode})"))
    if digest(library) != before or digest(target) != code:
        raise NativeFixError("HiGHS library changed during verification; rerun the build")
    atomic_write(stamp, (json.dumps(receipt(code, before), indent=2) + "\n").encode())


def ensure_highs_fix(source, jobs, env, run, *, log_path=None, verbose=False):
    source = Path(source).resolve()
    if fixed_library_ready(source):
        return
    # Check the build location before changing any dependency source.
    cache = source / "build/CMakeCache.txt"
    original_location = None
    if cache.is_file():
        for line in cache.read_text().splitlines():
            if line.startswith("CMAKE_HOME_DIRECTORY:INTERNAL="):
                original_location = line.split("=", 1)[1]
    if (not original_location or Path(original_location).resolve() != source or
            not (source / "CMakeLists.txt").is_file()):
        raise NativeFixError("HiGHS needs its integer-bound correction, but the native build "
                             "cache is missing or belongs to another location. Existing files "
                             "were preserved. Use a corrected native archive or rebuild the "
                             "dependencies with install.py; see docs/install.md.")
    prepare_highs_fix(source)
    # A restored old library may have a newer timestamp than the corrected
    # source. Force this one verified compilation unit to rebuild, not a clean
    # of the complete dependency tree.
    target, _, _ = paths(source)
    target.touch()
    print("Applying the HiGHS integer-bound correction; rebuilding HiGHS only.", flush=True)
    run(["cmake", "--build", source / "build", "--config", "Release", "--target", "highs",
         "--parallel", jobs], cwd=source.parent.parent, env=env, log_path=log_path,
        verbose=verbose, label="Compiling corrected HiGHS")
    record_fixed_build(source)


def main():
    try:
        if len(sys.argv) == 3 and sys.argv[1] == "--verify-library":
            verify_library(Path(sys.argv[2]))
            return 0
        if len(sys.argv) != 1:
            raise NativeFixError("This internal build helper accepts no user options")
        # Lazy import lets the installer call the shared functions above.
        import install
        root = Path(__file__).resolve().parent
        try:
            jobs = min(2, install.default_jobs(install.build_resources()))
            ensure_highs_fix(root / "third_party/or-tools", jobs, dict(os.environ), install.run,
                             log_path=root / "build/native-fixes.log")
        except install.InstallError as error:
            raise NativeFixError(str(error)) from error
        return 0
    except (NativeFixError, OSError, AttributeError, subprocess.SubprocessError) as error:
        print(f"Native dependency check: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

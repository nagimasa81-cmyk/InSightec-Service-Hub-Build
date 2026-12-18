from __future__ import annotations
import hashlib, json, os, re, shutil, subprocess, sys, time, zipfile
from collections import deque
from pathlib import Path

def read_json(path: Path) -> dict:
    try: return json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception: return {}

def write_json(path: Path, data: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2)+"\n", encoding="utf-8")

def sha256(path: Path) -> str:
    h=hashlib.sha256()
    with path.open("rb") as f:
        for b in iter(lambda:f.read(1024*1024), b""): h.update(b)
    return h.hexdigest()

def latest_source_zip(module_dir: Path, exact: str="") -> Path:
    """Return the one authoritative SOURCE ZIP for a module.

    No newest-file selection, no Registry filename fallback, and no automatic
    substitution are allowed. An explicit name may be supplied by an internal
    caller, otherwise the module directory must contain exactly one SOURCE ZIP.
    """
    if exact:
        p=module_dir/exact
        if not p.is_file():
            raise FileNotFoundError(f"Exact SOURCE ZIP not found: {p}")
        return p
    source_zips=sorted(
        [p for p in module_dir.glob("*.zip") if "SOURCE" in p.name.upper()],
        key=lambda p:p.name.lower(),
    )
    if len(source_zips)!=1:
        names=", ".join(p.name for p in source_zips) or "none"
        raise RuntimeError(
            f"Expected exactly one SOURCE ZIP in {module_dir}; found {len(source_zips)}: {names}"
        )
    return source_zips[0]

def extract_zip(source: Path, destination: Path) -> Path:
    if destination.exists(): shutil.rmtree(destination, ignore_errors=True)
    destination.mkdir(parents=True)
    with zipfile.ZipFile(source) as z: z.extractall(destination)
    children=[p for p in destination.iterdir() if p.name not in {"__MACOSX"}]
    while len(children)==1 and children[0].is_dir():
        destination=children[0]; children=[p for p in destination.iterdir() if p.name!="__MACOSX"]
    return destination

def find_files(root: Path, names: tuple[str,...]) -> list[Path]:
    bad={"build","dist","dist_nuitka",".venv","venv","site-packages","__pycache__"}
    return [p for p in root.rglob("*") if p.is_file() and p.name.lower() in names and not any(x in bad for x in p.parts)]

def metadata(root: Path) -> tuple[dict,dict]:
    versions=find_files(root,("version.json",)); configs=find_files(root,("build_config.json",))
    version=read_json(versions[0]) if versions else {}
    config=read_json(configs[0]) if configs else {}
    contracts=find_files(root,("insightec_build_contract.json",))
    if len(contracts) > 1:
        raise RuntimeError("Multiple insightec_build_contract.json files found; fixed build contract must be unique: " + ", ".join(str(p.relative_to(root)) for p in contracts))
    if contracts:
        contract_path=contracts[0]
        contract=read_json(contract_path)
        build=contract.get("build", {}) if isinstance(contract, dict) else {}
        contract_dir=contract_path.parent
        def rel_from_root(name: str) -> str:
            if not name: return ""
            return str((contract_dir/name).relative_to(root)).replace("\\", "/")
        config["entry_point"] = rel_from_root(str(contract.get("root_marker", "")))
        config["build_script"] = rel_from_root(str(build.get("file", "")))
        config["expected_exe_patterns"] = build.get("expected_exe_patterns", [])
        config["output_directories"] = [rel_from_root(str(x)) for x in build.get("output_directories", [])]
        config["build_contract_path"] = str(contract_path.relative_to(root)).replace("\\", "/")
        config["strict_contract"] = True
    return version, config

def detect_requirements(root: Path) -> list[Path]:
    return sorted([p for p in root.rglob("requirements*.txt") if p.is_file() and "site-packages" not in p.parts], key=lambda p:(len(p.parts),p.name))

def detect_entry(root: Path, configured: str="") -> Path:
    if configured:
        direct=root/configured
        if direct.is_file(): return direct
        matches=[p for p in root.rglob(Path(configured).name) if p.is_file()]
        if len(matches)==1: return matches[0]
    specs=sorted(root.rglob("*.spec"), key=lambda p:(len(p.parts),p.name))
    if specs: return specs[0]
    for name in ("main.py","app.py","launcher.py","run.py","start.py","hub_app.py"):
        found=sorted(root.rglob(name), key=lambda p:(len(p.parts),p.as_posix()))
        if found: return found[0]
    candidates=[]
    for p in root.rglob("*.py"):
        try: text=p.read_text(encoding="utf-8",errors="ignore")
        except: continue
        score=(100 if "__main__" in text else 0)+(60 if "QApplication" in text else 0)+(40 if "def main(" in text else 0)
        candidates.append((score,-len(p.parts),p))
    if candidates and max(candidates)[0]>0: return max(candidates)[2]
    raise FileNotFoundError("Entry point/spec not detected")

def run(cmd:list[str], cwd:Path, log:Path, env:dict|None=None):
    log.parent.mkdir(parents=True,exist_ok=True)
    command_text=subprocess.list2cmdline(cmd)
    print("[RUN]", command_text, flush=True)
    tail=deque(maxlen=80)
    with log.open("a",encoding="utf-8",errors="replace") as f:
        p=subprocess.Popen(cmd,cwd=cwd,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,encoding="utf-8",errors="replace",env=env)
        assert p.stdout
        for line in p.stdout:
            print(line,end="")
            f.write(line)
            tail.append(line.rstrip())
        rc=p.wait()
    if rc:
        useful=[line for line in tail if line.strip()]
        context="\n".join(useful[-40:])
        reason=""
        if any("AssertionError" in line for line in useful):
            reason="Module source verification assertion failed. Check VERSION, version.json, APP_VERSION and APP_COMMIT consistency."
        elif any("ModuleNotFoundError" in line for line in useful):
            reason="A required Python module was not available during the module build."
        elif any("FileNotFoundError" in line for line in useful):
            reason="The fixed module build referenced a file that was not present."
        message=f"Command failed ({rc}): {command_text}"
        if reason: message += f"\nFailure reason: {reason}"
        if context: message += f"\nLast build output:\n{context}"
        message += f"\nFull log: {log}"
        raise RuntimeError(message)

def locate_payload(root:Path, expected_patterns:list[str]|None=None, output_directories:list[str]|None=None, not_before:float=0)->tuple[Path,Path]:
    excluded=(".venv","venv","site-packages","__pycache__")
    search_roots=[]
    for raw in output_directories or []:
        candidate=root/raw
        if candidate.is_dir(): search_roots.append(candidate)
    if not search_roots: search_roots=[root]
    exes=[]
    for base in search_roots:
        for p in base.rglob("*.exe"):
            if not p.is_file() or any(x in p.parts for x in excluded): continue
            if not_before and p.stat().st_mtime < not_before-2: continue
            exes.append(p)
    patterns=[x.lower() for x in (expected_patterns or []) if x]
    if patterns:
        matched=[]
        import fnmatch
        for p in exes:
            rel=str(p.relative_to(root)).replace("\\","/").lower()
            if any(fnmatch.fnmatch(rel,pat.lower()) or fnmatch.fnmatch(p.name.lower(),pat.lower()) for pat in patterns): matched.append(p)
        if matched: exes=matched
    if not exes: raise FileNotFoundError("A newly generated EXE was not found in the expected output")
    exe=max(exes,key=lambda p:(p.stat().st_size,p.stat().st_mtime))
    if exe.stat().st_size < 100*1024: raise RuntimeError(f"Generated EXE is unexpectedly small: {exe} ({exe.stat().st_size} bytes)")
    return exe.parent,exe



def _qt_source_detected(source_root: Path) -> bool:
    for p in source_root.rglob("*.py"):
        if any(x in p.parts for x in (".venv","venv","site-packages","build","dist","__pycache__")):
            continue
        try:
            text=p.read_text(encoding="utf-8",errors="ignore")[:200000]
        except Exception:
            continue
        if any(token in text for token in ("PySide6","PyQt6","PySide2","PyQt5")):
            return True
    return False

def _qt_runtime_paths() -> dict[str, Path]:
    """Resolve the Qt installation used by the active build Python.

    This is deterministic: only the active interpreter is queried. No search
    through unrelated Python installations is performed.
    """
    code=(
        "import json\n"
        "from PySide6.QtCore import QLibraryInfo\n"
        "print(json.dumps({"
        "'plugins': QLibraryInfo.path(QLibraryInfo.LibraryPath.PluginsPath),"
        "'binaries': QLibraryInfo.path(QLibraryInfo.LibraryPath.BinariesPath)"
        "}))"
    )
    try:
        out=subprocess.check_output([sys.executable,"-c",code],text=True,encoding="utf-8",errors="replace")
        data=json.loads(out.strip().splitlines()[-1])
        return {k:Path(v) for k,v in data.items() if v}
    except Exception:
        return {}

def deploy_qt_runtime(payload: Path, exe: Path, source_root: Path, log: Path) -> dict:
    """Ensure a directory-style Qt payload contains its platform plugins.

    First use windeployqt from the active PySide6 installation when available.
    Then deterministically copy required plugin directories from that same Qt
    installation. No unrelated Qt/Python installation is searched.
    """
    if not _qt_source_detected(source_root):
        return {"qt_app":False,"status":"not_required"}
    if not payload.is_dir():
        return {"qt_app":True,"status":"single_file_or_non_directory"}
    sibling_files=[p for p in payload.iterdir() if p.is_file()]
    dlls=list(payload.rglob("*.dll"))
    directory_bundle=len(sibling_files)>1 or bool(dlls)
    if not directory_bundle:
        return {"qt_app":True,"status":"one_file_bundle"}
    existing=list(payload.rglob("qwindows.dll"))
    if existing:
        return {"qt_app":True,"status":"already_present","qwindows":len(existing)}

    paths=_qt_runtime_paths()
    plugins=paths.get("plugins")
    binaries=paths.get("binaries")
    actions=[]
    deployer=None
    if binaries:
        candidate=binaries/("windeployqt.exe" if os.name=="nt" else "windeployqt")
        if candidate.is_file(): deployer=candidate
    if deployer is None:
        found=shutil.which("windeployqt") or shutil.which("windeployqt.exe")
        if found: deployer=Path(found)
    if deployer and os.name=="nt":
        try:
            run([str(deployer),"--no-translations",str(exe)],payload,log)
            actions.append(f"windeployqt:{deployer}")
        except Exception as exc:
            actions.append(f"windeployqt_failed:{type(exc).__name__}")

    # Copy only known runtime plugin groups from the active PySide6 install.
    # platforms is mandatory; the others prevent common image/style/TLS startup failures.
    groups=("platforms","imageformats","styles","iconengines","tls","networkinformation")
    copied=[]
    if plugins and plugins.is_dir():
        for group in groups:
            src=plugins/group
            if not src.is_dir():
                continue
            dst=payload/group
            dst.mkdir(parents=True,exist_ok=True)
            for item in src.iterdir():
                target=dst/item.name
                if item.is_dir():
                    shutil.copytree(item,target,dirs_exist_ok=True)
                else:
                    shutil.copy2(item,target)
            copied.append(group)
    actions.append("plugins:"+",".join(copied))
    qwindows=list(payload.rglob("qwindows.dll"))
    if not qwindows:
        raise RuntimeError(
            "Qt runtime repair failed: platforms/qwindows.dll could not be deployed "
            f"from active Python {sys.version.split()[0]} (plugins={plugins})"
        )
    return {"qt_app":True,"status":"repaired","qwindows":len(qwindows),"actions":actions,"plugins_path":str(plugins or "")}

_QT_VERSION_RE = re.compile(rb"Qt 6\.\d{1,2}\.\d{1,2}")

def _embedded_qt_version(dll_path: Path) -> str | None:
    """Best-effort: Qt's own DLLs embed a human-readable "Qt 6.x.y" build
    string in their binary (the same string 'strings foo.dll | grep "Qt 6"'
    finds). Not guaranteed for every build, but reliable enough to catch a
    genuine version mismatch between the platform plugin and the Qt core
    libraries it has to load against.
    """
    try:
        data = dll_path.read_bytes()
    except OSError:
        return None
    m = _QT_VERSION_RE.search(data)
    return m.group(0).decode("ascii") if m else None

def _qt_plugin_version_mismatch(payload: Path, qwindows: Path) -> str:
    """Return a description of a Qt version mismatch between
    platforms/qwindows.dll and the Qt core DLL shipped beside the EXE, or
    "" if they agree or either version could not be read.

    This is the believed root cause of a build that reports success but
    produces an EXE that fails at runtime with "no Qt platform plugin
    could be initialized": the platform-plugin DLL is physically present
    (so the older presence-only check here passed) but was built against
    a different Qt than the core DLLs sitting next to the EXE, so Qt's
    own internal build-id check silently refuses to load it. That can
    happen whenever the actual Qt that gets deployed differs from the Qt
    used for a previous, reused build -- e.g. a floating PySide6 version
    requirement resolving to a newer release the first time a source
    change forces a real rebuild instead of a cache hit.
    """
    plugin_version = _embedded_qt_version(qwindows)
    if not plugin_version:
        return ""
    for core_dll in payload.glob("Qt6Core*.dll"):
        core_version = _embedded_qt_version(core_dll)
        if core_version and core_version != plugin_version:
            return f"{qwindows.name} is {plugin_version} but {core_dll.name} is {core_version}"
    return ""

def verify_payload(payload:Path, exe:Path, source_root:Path)->dict:
    if not exe.is_file(): raise FileNotFoundError(f"EXE missing: {exe}")
    if exe.stat().st_size < 100*1024: raise RuntimeError(f"EXE too small: {exe.stat().st_size} bytes")
    qt_app=_qt_source_detected(source_root)
    dlls=list(payload.rglob("*.dll"))
    qwindows=[p for p in payload.rglob("qwindows.dll")]
    # One-file executables legitimately have no side DLLs. For directory payloads, Qt platforms must be present.
    sibling_files=[p for p in payload.iterdir() if p.is_file()] if payload.is_dir() else []
    directory_bundle=len(sibling_files)>1 or bool(dlls)
    if qt_app and directory_bundle and not qwindows:
        raise RuntimeError("Qt application payload is missing platforms/qwindows.dll")
    if qt_app and qwindows:
        # Run even when qwindows.dll was already present (i.e. even on the
        # fast path that previously skipped deploy_qt_runtime entirely) --
        # presence alone does not mean it matches the Qt actually bundled
        # for this build.
        mismatch = _qt_plugin_version_mismatch(payload, qwindows[0])
        if mismatch:
            raise RuntimeError(
                "Qt platform plugin / Qt core version mismatch -- this build "
                f"would fail at runtime with 'no Qt platform plugin could be "
                f"initialized' ({mismatch}). Check for a floating PySide6 "
                "version in requirements.txt resolving to a different "
                "release than the last known-good build."
            )
    return {"exe_size":exe.stat().st_size,"dll_count":len(dlls),"qt_app":qt_app,"qwindows":len(qwindows),"directory_bundle":directory_bundle}

def _windows_for_pid(pid: int) -> list[tuple[int, str, str]]:
    """Return (hwnd, class_name, window_text) for every top-level window
    belonging to the given process ID, using only the standard-library
    ctypes module (no pywin32 dependency, so it needs nothing extra in
    the CI runner this build already uses).
    """
    if os.name != "nt":
        return []
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    found: list[tuple[int, str, str]] = []
    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _enum_proc(hwnd, lparam):
        owner_pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner_pid))
        if owner_pid.value != pid:
            return True
        class_buf = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(hwnd, class_buf, 256)
        text_len = user32.GetWindowTextLengthW(hwnd)
        text_buf = ctypes.create_unicode_buffer(text_len + 1)
        if text_len:
            user32.GetWindowTextW(hwnd, text_buf, text_len + 1)
        found.append((hwnd, class_buf.value, text_buf.value))
        return True

    user32.EnumWindows(WNDENUMPROC(_enum_proc), 0)
    return found


def _dialog_child_text(hwnd: int) -> str:
    """Best-effort: a native MessageBox's actual message body lives in a
    child STATIC control, not the dialog's own title-bar text, so this
    walks the dialog's children to recover it for the failure message."""
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    pieces: list[str] = []
    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _enum_child(child_hwnd, lparam):
        length = user32.GetWindowTextLengthW(child_hwnd)
        if length:
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(child_hwnd, buf, length + 1)
            if buf.value.strip():
                pieces.append(buf.value.strip())
        return True

    try:
        user32.EnumChildWindows(hwnd, WNDENUMPROC(_enum_child), 0)
    except Exception:
        pass
    return " | ".join(pieces)


def _find_fatal_dialog(pid: int) -> str:
    """If the process has a native Windows dialog open (class "#32770",
    the standard MessageBox dialog class), return a diagnostic string
    describing it; otherwise "".

    Added after an incident where a built EXE's Qt platform plugin
    failed to initialize at runtime ("This application failed to start
    because no Qt platform plugin could be initialized.") and the CI
    smoke test still reported success. The failure shows as a native,
    modal Win32 dialog thrown from inside Qt's own startup code, before
    QApplication ever hands control back to Python -- nothing in the
    built application's own Python code runs or can write a marker, and
    an unattended CI run has no one to click "OK", so the process simply
    sits there, indistinguishable from "still running" to a plain
    process-alive check. A real, successfully created Qt main window is
    never this system dialog class, so finding one here is a specific,
    low-risk signal (it does not fire for a normally-running app) that
    the process is stuck on a fatal native error rather than legitimately
    still starting up or running.
    """
    try:
        windows = _windows_for_pid(pid)
    except Exception:
        return ""
    for hwnd, class_name, title in windows:
        if class_name == "#32770":
            body = _dialog_child_text(hwnd)
            return f"title={title!r} text={body!r}" if body else f"title={title!r}"
    return ""


def smoke_test_exe(exe:Path, log:Path, seconds:int=12)->dict:
    if os.name != "nt": return {"status":"skipped_non_windows"}
    env=os.environ.copy(); env.setdefault("QT_LOGGING_RULES","*.debug=false")
    log.parent.mkdir(parents=True,exist_ok=True)
    result_path=log.parent/"smoke_test_result.json"
    startup_error=log.parent/"startup_error.log"
    for stale in (result_path,startup_error):
        try: stale.unlink()
        except FileNotFoundError: pass
    env["INSIGHTEC_SMOKE_TEST"]="1"
    env["INSIGHTEC_SMOKE_RESULT"]=str(result_path)
    env["INSIGHTEC_STARTUP_ERROR"]=str(startup_error)
    with log.open("a",encoding="utf-8",errors="replace") as f:
        f.write(f"\n[SMOKE] launching {exe}\n")
        creationflags=getattr(subprocess,"CREATE_NEW_PROCESS_GROUP",0)
        p=subprocess.Popen([str(exe)],cwd=exe.parent,stdout=f,stderr=subprocess.STDOUT,env=env,creationflags=creationflags)
        try:
            rc=p.wait(timeout=seconds)
            if rc != 0:
                detail=""
                if startup_error.is_file():
                    detail=startup_error.read_text(encoding="utf-8",errors="replace")[-12000:]
                elif log.is_file():
                    detail=log.read_text(encoding="utf-8",errors="replace")[-12000:]
                raise RuntimeError(f"EXE exited during smoke test with code {rc}" + (f"\nStartup diagnostics:\n{detail}" if detail else ""))
            marker=read_json(result_path) if result_path.is_file() else {}
            # Applications that support the deterministic probe must write PASS.
            if marker and marker.get("status") != "pass":
                raise RuntimeError(f"EXE smoke marker did not report PASS: {marker}")
            return {"status":"exited_cleanly","exit_code":rc,"seconds":seconds,"marker":marker}
        except subprocess.TimeoutExpired:
            # Check for a fatal native dialog (e.g. Qt's "no Qt platform
            # plugin could be initialized") BEFORE terminating the
            # process -- terminate() closes the window this looks for.
            dialog_detail = _find_fatal_dialog(p.pid)
            p.terminate()
            try: p.wait(timeout=5)
            except subprocess.TimeoutExpired: p.kill()
            if dialog_detail:
                # The process never exited (so the rc!=0 branch above
                # never ran) and it never wrote a smoke marker, but it is
                # not healthy either: it is stuck showing a native system
                # dialog (class #32770), which a real, successfully
                # started Qt main window never is. A GUI app that is
                # supposed to just keep running when healthy makes
                # "still running after the timeout" useless on its own
                # for telling that apart from "permanently stuck on a
                # fatal, unattended startup dialog" -- this check is
                # what tells them apart.
                raise RuntimeError(
                    "EXE appears stuck on a native system dialog instead of "
                    f"starting normally (found class #32770 window; {dialog_detail})"
                )
            return {"status":"running","seconds":seconds}

def copy_payload(payload:Path,dest:Path):
    if dest.exists(): shutil.rmtree(dest,ignore_errors=True)
    shutil.copytree(payload,dest)

def zip_dir(source:Path,target:Path):
    target.parent.mkdir(parents=True,exist_ok=True)
    if target.exists(): target.unlink()
    with zipfile.ZipFile(target,"w",zipfile.ZIP_DEFLATED,compresslevel=6) as z:
        for p in source.rglob("*"):
            if p.is_file(): z.write(p,p.relative_to(source))

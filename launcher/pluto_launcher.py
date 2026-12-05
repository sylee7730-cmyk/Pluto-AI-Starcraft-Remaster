"""Pluto Remastered Launcher - 설치 / 실행 / 업데이트를 한 곳에서 처리하는 런처.

[역할]
  - 내 GitHub 저장소의 팀전 브리지 릴리스와
    Pluto 공식 배포본(tscmoo/pluto)을 내려받아 설치한다.
  - 설치/업데이트 직후 브리지의 -VerifyOnly 로 호환성을 검증하고,
    실패하면 이전 상태로 자동 복구한다.
  - 실행 모드(오프라인 1대1 / 멀티플레이 1대1 / 1대다)를 드롭다운으로 선택해 실행한다.
    래더·랭크 매치용 기능은 없다.

[요구 사항] Windows 64비트, Python 3.9+ (표준 라이브러리만 사용. 트레이 아이콘만 pystray·Pillow 를 쓰며, 없으면 그 기능만 꺼진다)

[구조]
  1. 상수 / 경로        4. 컴포넌트 설치(브리지, Pluto)
  2. 공통 유틸          5. 검증 / 실행
  3. 환경 점검          6. GUI
"""
from __future__ import annotations

import ctypes
import hashlib
import json
import locale
import logging
import os
import platform
import queue
import re
import shutil
import subprocess
import threading
import tkinter as tk
import traceback
import urllib.error
import urllib.request
import zipfile
from dataclasses import asdict, dataclass, fields
from datetime import datetime
from pathlib import Path, PurePosixPath
from tkinter import filedialog, messagebox, ttk
from tkinter.scrolledtext import ScrolledText
from typing import Any, Callable, Optional

try:  # 트레이 아이콘은 선택 기능이다. 라이브러리를 못 불러오면(없거나 화면이 없으면) 최소화가 평소처럼 동작한다.
    import pystray
    from PIL import Image, ImageDraw
except Exception:
    pystray = None

# ============================================================
# 1. 상수 / 경로
# ============================================================
APP_NAME = "Pluto Remastered Launcher"
APP_VERSION = "2.6.0"

PLUTO_REPO = "tscmoo/pluto"
GITHUB_API = "https://api.github.com/repos"

SUPPORTED_GAME_VERSION = "1.23.10.13515"  # 브리지가 지원하는 리마스터 빌드

@dataclass(frozen=True)
class SupportedPluto:
    """브리지가 연결 방법을 아는 Pluto 배포본 (SHA-256 은 tscmoo/pluto 릴리스 노트의 값)."""
    zip_sha256: str
    files: dict[str, str]      # ZIP 안의 파일 -> SHA-256
    verified: bool             # 게임 안에서 동작을 직접 확인했는지
    resign_env: bool           # BWRL_RESIGN_THRESHOLD 환경 변수로 기권을 끌 수 있는지 (v2.0 이상)


# '설치' 버튼이 받는 기본 버전: 게임 안에서 동작을 확인한 것
DEFAULT_PLUTO_TAG = "cog2026-2578600"
# 브리지(src/pluto_releases.h, scripts/start-pluto.ps1)가 받아들이는 목록과 같아야 한다.
SUPPORTED_PLUTO = {
    "cog2026-2578600": SupportedPluto(
        zip_sha256="d4e2225446f5048e131065357173952f0286586da77ebb8bddf7fc766c3844a5",
        files={
            "pluto.dll": "7e360b643c8c0156c03fe0cad9972a3058138ccfe22f921c5b4e0cd0aaf0abef",
            "pluto/pluto_infer.exe": "ad880d8be52a6ef03893fa20644b6627e04fcd55e030178c6d52486b82340f2b",
            "pluto/pluto_weights.bin": "00b400eace6e4782202ebdcb3c30db76054aaa6a08c6a7dcb59575abc2d0a26e",
        },
        verified=True, resign_env=False),
    "v2.0": SupportedPluto(
        zip_sha256="17544fc3ab32e3e2823646887e021cf998362348d73740817e94d1a78aa6209d",
        files={
            "pluto.dll": "603fea2f77a4b652f29b832c2977cf5bc9d83bbcb927febd04499220020ce3bc",
            "pluto/pluto_infer.exe": "3f2814a51034b9817b396e52b38d30341ede506a2baedc7cbc11cb6ebcece2cc",
            "pluto/pluto_weights.bin": "c53a559b4910777dc0e1c561c0d89d243091f465d8e9fc0f5f72e56597067d86",
        },
        verified=False, resign_env=True),
}

# 기권 코드 제거 패치: CoG 2026 pluto.dll 의 "승률이 기준 이하로 N프레임 지속" 비교값(0xef)을
# 절대 넘을 수 없는 값(0x7fffffff)으로 바꾼다. 4바이트 변경이며 다른 동작은 그대로다.
NO_RESIGN_PATCH_OFFSET = 0xA555
NO_RESIGN_ORIGINAL_BYTES = bytes.fromhex("81faef000000")   # cmp edx, 0xef
NO_RESIGN_PATCHED_BYTES = bytes.fromhex("81faffffff7f")    # cmp edx, 0x7fffffff
NO_RESIGN_SHA256 = "ed19fff2ff212fcbf8e7b286aebb825754ce8d747cda45e03a75d70f146e0224"
PLUTO_DLL_ORIGINAL_SHA256 = SUPPORTED_PLUTO["cog2026-2578600"].files["pluto.dll"]  # 기권 코드 제거 패치의 대상
PLUTO_DLL_BACKUP_NAME = "pluto.dll.orig"

REQUIRED_BRIDGE_FILES = ("scripts/start-pluto.ps1", "bin/pluto-scr.dll", "bin/scr-loader.exe")
REQUIRED_PLUTO_FILES = ("pluto.dll", "pluto/pluto_infer.exe", "pluto/pluto_weights.bin")

# 브리지 README에 기재된 오류 문구. 종료 코드가 0이어도 이 문구가 있으면 실패로 본다.
VERIFY_FAILURE_MARKERS = ("Unsupported or damaged file", "Missing file")

# 게임 속도 프리셋: 표시 이름 -> start-pluto.ps1 의 -SpeedMs 값 (프레임당 ms, None이면 인자 생략)
# 스타크래프트 속도 옵션의 프레임 간격: Slow 83 / Normal 67 / Fast 56 / Faster 48 / Fastest 42
SPEED_PRESETS: dict[str, Optional[int]] = {
    "Pluto 기본 (제한 해제, 가능한 한 빠르게)": None,
    "게임 설정 따름 (인게임 속도 옵션 사용)": -1,
    "Fastest (42ms)": 42,
    "Faster (48ms)": 48,
    "Fast (56ms)": 56,
    "Normal (67ms)": 67,
    "Slow (83ms)": 83,
}
DEFAULT_SPEED_LABEL = "Fastest (42ms)"

PF_AVX2_INSTRUCTIONS_AVAILABLE = 40  # IsProcessorFeaturePresent 상수
RECOMMENDED_LOGICAL_CORES = 6
EARLY_EXIT_WAIT_SEC = 5
POLL_INTERVAL_MS = 100

OK, WARN, BAD, UNKNOWN = "ok", "warn", "bad", "unknown"
LEVEL_COLORS = {OK: "#1a7f37", WARN: "#9a6700", BAD: "#cf222e", UNKNOWN: "#57606a"}

def install_notice(repo: str) -> str:
    return (
        "다음을 내려받아 함께 설치합니다.\n\n"
        f"  · 팀전 브리지: github.com/{repo} 의 최신 릴리스\n"
        "    (직접 만든 저장소이며 빌드된 DLL/EXE를 포함합니다)\n"
        f"  · Pluto {DEFAULT_PLUTO_TAG}: github.com/{PLUTO_REPO} 공식 릴리스 (SHA-256 검증)\n\n"
        "제3자 실행 파일이 게임 프로세스에 로드됩니다. 개인 PC에서 사용하세요.\n"
        "검증에 실패하면 이전 상태로 되돌립니다.\n\n"
        "계속할까요?"
    )


ONLINE_NOTICE = (
    "온라인(LAN·배틀넷) 모드입니다. 아래 내용을 확인하세요.\n\n"
    "  · 상대가 AI 대전임을 알고 동의한 커스텀 게임에서만 사용하세요.\n"
    "    방 이름에 'Pluto AI'처럼 표시하는 것을 권장합니다.\n"
    "  · 래더·랭크 매치에서는 사용하지 마세요 (블리자드 약관 위반).\n"
    "  · 배틀넷에서 봇을 쓰면 약관상 계정 제재를 받을 수 있으며, 책임은 사용자에게 있습니다.\n"
    "    같은 네트워크라면 LAN 방으로 하는 방법도 있습니다.\n"
    "  · 이 모드는 개발판(실험)입니다. 상대 PC에는 아무것도 설치할 필요가 없습니다.\n\n"
    "계속할까요?"
)
FOOTER_NOTICE = (
    "비공식 도구입니다. 온라인 모드는 상대가 동의한 커스텀 게임에서만 사용하고, "
    "래더·랭크 매치에서는 사용하지 마세요 (블리자드 약관 위반)."
)
SCRIPT_INVISIBLE_MESSAGE = (
    "PowerShell이 브리지의 시작 스크립트를 찾지 못했습니다.\n"
    "  {path}\n\n"
    "런처는 이 파일을 볼 수 있는데 PowerShell은 볼 수 없는 상태입니다. 원인 후보:\n"
    "  · Microsoft Store 버전 Python이 파일 저장 위치를 가상화한 경우\n"
    "    → build.bat으로 만든 exe 또는 python.org 버전 Python으로 실행하세요.\n"
    "  · 백신(Windows 보안)이 파일을 삭제·격리한 경우\n"
    "    → Windows 보안 → 바이러스 및 위협 방지 → 보호 기록에서 확인하세요.\n"
    "      브리지는 검증되지 않은 제3자 실행 파일이므로 탐지 사유를 확인한 뒤 판단하세요."
)

GUIDE_OFFLINE = (
    "Pluto를 시작했습니다. 게임 창이 뜨면:\n\n"
    "  1. Single Player → Expansion → 프로필 → Play Custom\n"
    "  2. 방을 만들고 상대·아군 Computer 배치\n"
    "  3. Pluto가 조종할 내 슬롯으로 시작"
)
GUIDE_ONLINE = (
    "Pluto를 시작했습니다. 게임 창이 뜨면:\n\n"
    "  1. Multiplayer → Expansion → 배틀넷 로그인 (또는 LAN)\n"
    "  2. 공개 커스텀 방 만들기 → 게임 방식과 슬롯 배치\n"
    "  3. 방 이름에 'Pluto AI'처럼 AI 대전임을 적고 시작"
)
# 아군 표시 방식: 표시 이름 -> (start-pluto.ps1 의 -AllyView 값, 실행 후 안내)
ALLY_VIEWS: dict[str, tuple[str, str]] = {
    "숨김 (기본)": ("hide", "아군 숨김"),
    "내 병력으로 인식 (실험)": ("own", "아군=내 병력"),
    "내 병력 + 행동 불가 표시 (실험)": ("stasis", "아군=행동 불가 병력"),
}
# 예전 버전이 저장한 이름은 새 이름으로 이어받는다 (사용자가 고른 값은 그대로 유지)
ALLY_VIEW_ALIASES = {"숨김 (예전 방식)": "숨김 (기본)", "내 병력으로 인식 (기본)": "내 병력으로 인식 (실험)"}
DEFAULT_ALLY_VIEW_LABEL = next(iter(ALLY_VIEWS))
# 팀 전력 합산 범위: 표시 이름 -> (start-pluto.ps1 의 -TeamStats 값, 안내문에 쓰는 짧은 이름)
TEAM_STATS_MODES: dict[str, tuple[str, Optional[str]]] = {
    "끔": ("off", None),
    "전투 유닛 + 킬 수 (권장)": ("army", "합산: 전투 유닛"),
    "킬 수만": ("kills", "합산: 킬 수"),
    "전부 (과신 경향 확인됨)": ("all", "합산: 전부"),
}
DEFAULT_TEAM_STATS_LABEL = "끔"
NO_RESIGN_PATCH_NOTICE = (
    "기존 버전(cog2026)은 기권을 끄려면 pluto.dll 의 4바이트를 고쳐야 합니다.\n\n"
    "  · 원본 파일의 해시와 해당 위치의 코드를 확인한 뒤 바꾸고, 원본은 pluto.dll.orig 로 백업합니다.\n"
    "  · '기권하지 않음' 체크를 끄고 실행하면 원래대로 되돌립니다.\n"
    "  · 팀전 브리지(패치 해시를 허용하는 빌드)가 필요합니다.\n"
    "  · 원작자의 의도를 바꾸는 수정이므로 개인 사용 범위에서만 쓰세요.\n\n"
    "지금 적용하고 실행할까요?"
)
CUSTOM_BRIDGE_REQUIRED = (
    "팀전 패치가 적용된 브리지가 필요합니다.\n\n"
    "  · 처음이면 '처음 설치'를, 이미 Pluto 가 있으면 '팀전 브리지 받기'를 누르세요.\n"
    "  · 직접 내려받은 빌드 ZIP 은 '더보기 → ZIP으로 브리지 적용…'으로 적용합니다.\n\n"
    "적용 후에 다시 실행하세요."
)


@dataclass(frozen=True)
class LaunchMode:
    """start-pluto.ps1 실행 모드. 게임 구성(1대1·1대다·팀전)은 방에서 정하고, 모드는 온라인 여부만 가른다."""
    label: str                 # 드롭다운 표시 이름
    flags: tuple[str, ...]     # start-pluto.ps1 에 넘길 스위치
    uses_speed: bool           # -SpeedMs 적용 여부 (온라인은 게임이 속도를 관리)
    is_online: bool            # LAN/배틀넷 사용 여부 (사용 전 안내 표시)
    runtime_dir: str           # 브리지 로그 폴더 이름
    guide: str                 # 실행 후 안내문


# -AnyGame: 게임 구성이 평소와 달라도 중단하지 않고 Pluto를 시작한다 (항상 켜짐)
COMMON_FLAGS = ("-Challenge", "-Allies", "-AnyGame")
LAUNCH_MODES = (
    LaunchMode("오프라인 (컴퓨터 상대)", COMMON_FLAGS, True, False, "runtime-allies", GUIDE_OFFLINE),
    LaunchMode("온라인 (LAN·배틀넷 커스텀 방)", ("-Multiplayer", *COMMON_FLAGS), False, True,
               "runtime-allies", GUIDE_ONLINE),
)
DEFAULT_MODE = LAUNCH_MODES[0]


def mode_for_label(label: str) -> LaunchMode:
    """저장된 이름으로 모드를 찾는다. 예전 버전의 모드 이름이면 온라인 여부만 이어받는다."""
    for mode in LAUNCH_MODES:
        if mode.label == label:
            return mode
    return LAUNCH_MODES[1] if ("온라인" in label or "멀티플레이" in label) else DEFAULT_MODE


def resolve_data_dir() -> Path:
    """설치 데이터 폴더를 정한다.

    - AppData 는 피한다: Microsoft Store 버전 Python 은 AppData 쓰기를 가상화해서
      PowerShell 같은 다른 프로그램에는 파일이 보이지 않는 문제가 있다.
    - 한글 사용자명 경로는 피하기 위해 ASCII 경로를 우선하고, 아니면 C:\\ 바로 아래를 쓴다.
    """
    override = os.environ.get("PLUTO_LAUNCHER_HOME")
    if override:
        return Path(override)
    candidate = Path.home() / "PlutoRemasterLauncher"
    if str(candidate).isascii():
        return candidate
    return Path(os.environ.get("SystemDrive", "C:") + "\\") / "PlutoRemasterLauncher"


DATA_DIR = resolve_data_dir()
BRIDGE_DIR = DATA_DIR / "bridge"
PLUTO_DIR = DATA_DIR / "pluto"
DOWNLOAD_DIR = DATA_DIR / "downloads"
STAGING_DIR = DATA_DIR / "staging"
BACKUP_DIR = DATA_DIR / "backup"
CONFIG_PATH = DATA_DIR / "config.json"
LOG_PATH = DATA_DIR / "launcher.log"
LAUNCH_LOG_PATH = DATA_DIR / "last_launch.log"
LOGS_DIR = DATA_DIR / "logs"
MAX_LOG_BYTES = 20 * 1024 * 1024   # 이보다 큰 로그 파일은 모으지 않는다
KEEP_LOG_BUNDLES = 10              # 모아 둔 ZIP 은 최근 10개만 남긴다
CUSTOM_BRIDGE_MARKER = BRIDGE_DIR / "CUSTOM_BUILD.txt"
CUSTOM_BRIDGE_BACKUP_DIR = BACKUP_DIR / "custom_bridge_prev"
CUSTOM_BRIDGE_FILES = ("bin/pluto-scr.dll", "bin/scr-loader.exe", "scripts/start-pluto.ps1")
DEFAULT_CUSTOM_BRIDGE_REPO = "sylee7730-cmyk/Pluto-AI-Starcraft-Remaster"  # 팀전 패치를 빌드하는 저장소 (config.json 에서 변경 가능)
CUSTOM_BRIDGE_ASSET = "pluto-bridge-allies.zip"
ALLIES_SWITCH_NAME = "$Allies"  # 팀전 패치가 적용된 start-pluto.ps1 에만 있는 매개 변수

log = logging.getLogger("pluto_launcher")


# ============================================================
# 2. 공통 유틸
# ============================================================
class LauncherError(Exception):
    """사용자에게 그대로 보여줄 수 있는 오류."""


ProgressCallback = Callable[[float], None]  # 0.0 ~ 1.0


class QueueLogHandler(logging.Handler):
    """로그를 GUI 이벤트 큐로 전달한다."""

    def __init__(self, event_queue: "queue.Queue[tuple]"):
        super().__init__()
        self.event_queue = event_queue

    def emit(self, record: logging.LogRecord) -> None:
        self.event_queue.put(("log", self.format(record)))


def log_verification(ok: bool, output: str) -> None:
    """호환성 검증 결과: 화면에는 한 줄, 스크립트의 원문 출력(영어)은 로그 파일에만 남긴다."""
    log.debug(output)
    log.info("호환성 검증 통과" if ok else "호환성 검증 실패")


def setup_logging(event_queue: "queue.Queue[tuple]") -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    log.setLevel(logging.DEBUG)   # 자세한 내용(해시, 실행 인자, 스크립트 원문)은 파일에만 남기고
    file_handler = logging.FileHandler(LOG_PATH, encoding="utf-8")
    file_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    gui_handler = QueueLogHandler(event_queue)
    gui_handler.setLevel(logging.INFO)   # 화면에는 핵심만 보인다
    gui_handler.setFormatter(logging.Formatter("%(message)s"))
    log.addHandler(file_handler)
    log.addHandler(gui_handler)


@dataclass
class Config:
    starcraft_exe: str = ""
    mode_label: str = DEFAULT_MODE.label
    speed_label: str = DEFAULT_SPEED_LABEL
    draw_graph: bool = False
    ally_view_label: str = DEFAULT_ALLY_VIEW_LABEL
    team_stats_label: str = DEFAULT_TEAM_STATS_LABEL
    no_resign: bool = True  # 기권하지 않음: v2.0 은 환경 변수로, 기존 버전(cog2026)은 pluto.dll 4바이트 패치로 (체크에 따라 적용·복원)
    pluto_tag: str = ""
    custom_bridge_repo: str = DEFAULT_CUSTOM_BRIDGE_REPO
    custom_bridge_tag: str = ""

    @classmethod
    def load(cls) -> "Config":
        try:
            data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return cls()
        known = {f.name for f in fields(cls)}
        config = cls(**{key: value for key, value in data.items() if key in known})
        config.ally_view_label = ALLY_VIEW_ALIASES.get(config.ally_view_label, config.ally_view_label)
        return config

    def save(self) -> None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        CONFIG_PATH.write_text(
            json.dumps(asdict(self), ensure_ascii=False, indent=2), encoding="utf-8"
        )


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _build_request(url: str, accept: str) -> urllib.request.Request:
    headers = {"User-Agent": f"{APP_NAME}/{APP_VERSION}", "Accept": accept}
    return urllib.request.Request(url, headers=headers)


def http_get_json(url: str) -> Any:
    try:
        with urllib.request.urlopen(
            _build_request(url, "application/vnd.github+json"), timeout=30
        ) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        if error.code == 403:
            raise LauncherError("GitHub API 요청 한도를 초과했습니다. 잠시 후 다시 시도하세요.") from error
        raise LauncherError(f"GitHub 요청 실패 (HTTP {error.code}): {url}") from error
    except (urllib.error.URLError, TimeoutError) as error:
        raise LauncherError(f"네트워크 연결에 실패했습니다: {error}") from error


def download_file(url: str, dest: Path, on_progress: ProgressCallback) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    on_progress(0.0)
    try:
        with urllib.request.urlopen(_build_request(url, "*/*"), timeout=60) as response, \
                dest.open("wb") as out:
            total = int(response.headers.get("Content-Length") or 0)
            received = 0
            while True:
                chunk = response.read(256 * 1024)
                if not chunk:
                    break
                out.write(chunk)
                received += len(chunk)
                if total:
                    on_progress(received / total)
    except (urllib.error.URLError, TimeoutError) as error:
        raise LauncherError(f"다운로드에 실패했습니다: {url}\n{error}") from error
    on_progress(1.0)


def extract_zip(zip_path: Path, dest: Path, strip_root: bool = False) -> None:
    """ZIP을 dest에 풀어낸다. 경로 이탈(zip-slip)을 차단하고 선택적으로 최상위 폴더를 제거한다."""
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    dest_resolved = dest.resolve()
    with zipfile.ZipFile(zip_path) as archive:
        for member in archive.infolist():
            parts = PurePosixPath(member.filename).parts
            if strip_root:
                parts = parts[1:]
            if not parts:
                continue
            target = dest.joinpath(*parts)
            if not target.resolve().is_relative_to(dest_resolved):
                raise LauncherError("압축 파일에 허용되지 않는 경로가 포함되어 있습니다.")
            if member.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(member) as source, target.open("wb") as out:
                shutil.copyfileobj(source, out)


def decode_output(raw: bytes) -> str:
    for encoding in ("utf-8", locale.getpreferredencoding(False)):
        try:
            return raw.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace")


def tail_lines(text: str, count: int = 15) -> str:
    return "\n".join(text.strip().splitlines()[-count:])


def has_failure_marker(output: str) -> bool:
    return any(marker in output for marker in VERIFY_FAILURE_MARKERS)


def get_file_version(path: Path) -> Optional[str]:
    """Windows 실행 파일의 파일 버전(a.b.c.d)을 읽는다. 읽지 못하면 None."""
    if os.name != "nt":
        return None
    from ctypes import wintypes

    class VsFixedFileInfo(ctypes.Structure):
        _fields_ = [
            ("dwSignature", wintypes.DWORD),
            ("dwStrucVersion", wintypes.DWORD),
            ("dwFileVersionMS", wintypes.DWORD),
            ("dwFileVersionLS", wintypes.DWORD),
            ("dwProductVersionMS", wintypes.DWORD),
            ("dwProductVersionLS", wintypes.DWORD),
            ("dwFileFlagsMask", wintypes.DWORD),
            ("dwFileFlags", wintypes.DWORD),
            ("dwFileOS", wintypes.DWORD),
            ("dwFileType", wintypes.DWORD),
            ("dwFileSubtype", wintypes.DWORD),
            ("dwFileDateMS", wintypes.DWORD),
            ("dwFileDateLS", wintypes.DWORD),
        ]

    version_dll = ctypes.windll.version
    size = version_dll.GetFileVersionInfoSizeW(str(path), None)
    if not size:
        return None
    buffer = ctypes.create_string_buffer(size)
    if not version_dll.GetFileVersionInfoW(str(path), 0, size, buffer):
        return None
    info_pointer = ctypes.c_void_p()
    info_length = ctypes.c_uint()
    if not version_dll.VerQueryValueW(
        buffer, "\\", ctypes.byref(info_pointer), ctypes.byref(info_length)
    ):
        return None
    info = ctypes.cast(info_pointer, ctypes.POINTER(VsFixedFileInfo)).contents
    ms, ls = info.dwFileVersionMS, info.dwFileVersionLS
    return f"{ms >> 16}.{ms & 0xFFFF}.{ls >> 16}.{ls & 0xFFFF}"


def hidden_process_options() -> dict:
    """자식 프로세스가 검은 콘솔 창을 띄우지 않도록 하는 subprocess 옵션."""
    if os.name != "nt":
        return {}
    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startupinfo.wShowWindow = subprocess.SW_HIDE
    return {"creationflags": subprocess.CREATE_NO_WINDOW, "startupinfo": startupinfo}


def hide_own_console() -> None:
    """python.exe 로 더블클릭 실행했을 때 뜨는 검은 창을 숨긴다.

    다른 터미널(cmd/PowerShell)에서 실행한 경우는 그 창을 건드리지 않는다.
    """
    if os.name != "nt":
        return
    kernel32 = ctypes.windll.kernel32
    console_window = kernel32.GetConsoleWindow()
    if not console_window:
        return
    process_ids = (ctypes.c_uint * 2)()
    if kernel32.GetConsoleProcessList(process_ids, 2) <= 1:  # 이 프로세스만 콘솔 사용 중
        ctypes.windll.user32.ShowWindow(console_window, 0)  # SW_HIDE


def is_starcraft_running() -> bool:
    if os.name != "nt":
        return False
    result = subprocess.run(
        ["tasklist", "/FI", "IMAGENAME eq StarCraft.exe", "/NH"],
        capture_output=True, **hidden_process_options(),
    )
    return b"StarCraft.exe" in result.stdout


def open_path(path: Path) -> None:
    if os.name == "nt":
        os.startfile(str(path))  # noqa: S606 - 탐색기/메모장으로 열기
    else:
        subprocess.Popen(["xdg-open", str(path)])


def reveal_file(path: Path) -> None:
    """탐색기에서 파일을 선택한 채로 폴더를 연다. 실패하면 그냥 폴더를 연다."""
    if os.name == "nt":
        try:
            subprocess.Popen(["explorer", "/select,", str(path)])
            return
        except OSError:
            pass
    open_path(path.parent)


# ============================================================
# 3. 환경 점검
# ============================================================
@dataclass
class StatusRow:
    level: str
    text: str


def check_system() -> StatusRow:
    if os.name != "nt":
        return StatusRow(BAD, "Windows 전용 프로그램입니다")
    if platform.machine().lower() not in ("amd64", "x86_64"):
        return StatusRow(BAD, "64비트 Windows가 필요합니다")
    if not ctypes.windll.kernel32.IsProcessorFeaturePresent(PF_AVX2_INSTRUCTIONS_AVAILABLE):
        return StatusRow(BAD, "CPU가 AVX2를 지원하지 않습니다 (Pluto 실행 불가)")
    cores = os.cpu_count() or 0
    if cores < RECOMMENDED_LOGICAL_CORES:
        return StatusRow(
            WARN, f"AVX2 지원 · 논리 코어 {cores}개 (권장 {RECOMMENDED_LOGICAL_CORES}개 이상, 게임이 느려질 수 있음)"
        )
    return StatusRow(OK, f"64비트 Windows · AVX2 지원 · 논리 코어 {cores}개")


REGISTRY_CANDIDATES = (
    (r"SOFTWARE\WOW6432Node\Blizzard Entertainment\StarCraft", "InstallPath"),
    (r"SOFTWARE\Blizzard Entertainment\StarCraft", "InstallPath"),
    (r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\StarCraft", "InstallLocation"),
    (r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\StarCraft", "InstallLocation"),
)
DEFAULT_INSTALL_SUBDIRS = (r"Program Files (x86)\StarCraft", r"Program Files\StarCraft",
                           r"StarCraft", r"Games\StarCraft")


def _iter_install_dirs():
    if os.name != "nt":
        return
    import winreg

    for subkey, value_name in REGISTRY_CANDIDATES:
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, subkey) as key:
                yield Path(winreg.QueryValueEx(key, value_name)[0])
        except OSError:
            continue
    for drive in "CDEFG":
        for subdir in DEFAULT_INSTALL_SUBDIRS:
            yield Path(f"{drive}:\\") / subdir


def find_starcraft_exe() -> Optional[Path]:
    """리마스터의 x86\\StarCraft.exe 를 레지스트리/기본 경로에서 찾는다."""
    for base in _iter_install_dirs():
        candidates = [base / "x86" / "StarCraft.exe"]
        if base.name.lower() == "x86":
            candidates.append(base / "StarCraft.exe")
        for exe in candidates:
            if exe.is_file():
                return exe
    return None


@dataclass
class Status:
    system: StatusRow
    starcraft: StatusRow
    bridge: StatusRow
    pluto: StatusRow
    can_install: bool
    installed: bool
    can_launch: bool


def _files_exist(root: Path, relative_paths: tuple[str, ...]) -> bool:
    return all((root / relative).is_file() for relative in relative_paths)


def compute_status(config: Config) -> Status:
    system = check_system()

    exe = Path(config.starcraft_exe) if config.starcraft_exe else None
    if exe is None or not exe.is_file():
        starcraft = StatusRow(BAD, "경로가 설정되지 않았습니다")
    else:
        version = get_file_version(exe)
        if version == SUPPORTED_GAME_VERSION:
            starcraft = StatusRow(OK, f"버전 {version} (지원)")
        elif version is None:
            starcraft = StatusRow(WARN, "경로 확인됨 (버전은 읽지 못함 - 검증 단계에서 최종 판정)")
        else:
            starcraft = StatusRow(
                WARN, f"버전 {version} - 지원 버전은 {SUPPORTED_GAME_VERSION} (브리지가 실행을 거부할 수 있음)"
            )

    bridge_ok = _files_exist(BRIDGE_DIR, REQUIRED_BRIDGE_FILES)
    if bridge_ok and has_custom_bridge():
        bridge = StatusRow(OK, "설치됨 (팀전 커스텀 빌드)")
    elif bridge_ok:
        bridge = StatusRow(WARN, "공식 빌드 (팀전 패치 없음) - '처음 설치'나 '팀전 브리지 받기'로 교체하세요")
    elif has_custom_bridge():
        names = ", ".join(Path(name).name for name in missing_bridge_files())
        bridge = StatusRow(BAD, f"파일 일부 없음: {names} (백신이 삭제했는지 확인하세요)")
    else:
        bridge = StatusRow(BAD, "미설치")
    pluto_ok = _files_exist(PLUTO_DIR, REQUIRED_PLUTO_FILES)
    if pluto_ok:
        variant = pluto_dll_variant()
        suffix = {"no_resign": ", 기권 코드 제거 패치", "unknown": ", 알 수 없는 dll"}.get(variant, "")
        pluto = StatusRow(WARN if variant == "unknown" else OK, f"설치됨 ({config.pluto_tag or '?'}{suffix})")
    else:
        pluto = StatusRow(BAD, "미설치")

    installed = bridge_ok and pluto_ok and has_custom_bridge()   # 실행할 수 있는 상태
    can_install = starcraft.level != BAD
    can_launch = installed and can_install and system.level != BAD
    return Status(system, starcraft, bridge, pluto, can_install, installed, can_launch)


# ============================================================
# 4. 컴포넌트 설치 (브리지, Pluto)
# ============================================================
@dataclass
class PlutoRelease:
    tag: str
    zip_name: str
    zip_url: str
    zip_sha256: Optional[str]
    published: str = ""      # 게시일 (YYYY-MM-DD)
    prerelease: bool = False
    engine: str = ""         # 릴리스 노트에서 추정한 추론 엔진 (CPU/GPU, 표시용)
    size_mb: int = 0


@dataclass
class CustomRelease:
    tag: str
    name: str
    url: str
    size_mb: int = 0
    sha256: Optional[str] = None


SHA256_LINE = re.compile(r"sha256\(([^)\s]+\.zip)\)\s*=\s*([0-9a-fA-F]{64})")


def guess_engine(release_notes: str) -> str:
    """릴리스 노트에서 추론 엔진 종류를 추정한다 (표시용이며 정확하지 않을 수 있음)."""
    text = release_notes.lower()
    if "cpu inference" in text or "cpu engine" in text:
        return "CPU"
    if "cuda" in text or "gpu inference" in text:
        return "GPU"
    return ""


def parse_pluto_release(data: dict) -> Optional[PlutoRelease]:
    """GitHub 릴리스 JSON을 PlutoRelease로 변환한다. ZIP 에셋이 없으면 None."""
    zip_assets = [asset for asset in data.get("assets", []) if asset["name"].lower().endswith(".zip")]
    if not zip_assets:
        return None
    asset = zip_assets[0]
    body = data.get("body") or ""
    hashes = {name: digest.lower() for name, digest in SHA256_LINE.findall(body)}
    zip_sha256 = hashes.get(asset["name"])
    known = SUPPORTED_PLUTO.get(data["tag_name"])
    if zip_sha256 is None and known:
        zip_sha256 = known.zip_sha256
    return PlutoRelease(
        tag=data["tag_name"],
        zip_name=asset["name"],
        zip_url=asset["browser_download_url"],
        zip_sha256=zip_sha256,
        published=(data.get("published_at") or "")[:10],
        prerelease=bool(data.get("prerelease")),
        engine=guess_engine(body),
        size_mb=round(asset.get("size", 0) / (1024 * 1024)),
    )


def fetch_pluto_release(tag: Optional[str] = None) -> PlutoRelease:
    """특정 태그(없으면 최신)의 릴리스 하나를 조회한다."""
    path = f"tags/{tag}" if tag else "latest"
    release = parse_pluto_release(http_get_json(f"{GITHUB_API}/{PLUTO_REPO}/releases/{path}"))
    if release is None:
        raise LauncherError("Pluto 릴리스에서 ZIP 파일을 찾지 못했습니다.")
    return release


def fetch_pluto_releases() -> list[PlutoRelease]:
    """GitHub에 올라온 Pluto 릴리스 목록(최신순)을 조회한다."""
    data = http_get_json(f"{GITHUB_API}/{PLUTO_REPO}/releases?per_page=30")
    releases = [release for release in map(parse_pluto_release, data) if release is not None]
    if not releases:
        raise LauncherError("선택할 수 있는 Pluto 릴리스가 없습니다.")
    return releases


def has_custom_bridge() -> bool:
    return CUSTOM_BRIDGE_MARKER.is_file()


def missing_bridge_files() -> list[str]:
    """설치된 브리지에서 사라진 필수 파일 (예: 백신이 삭제한 scr-loader.exe)."""
    return [name for name in REQUIRED_BRIDGE_FILES if not (BRIDGE_DIR / name).is_file()]


def bridge_script_text() -> str:
    try:
        return (BRIDGE_DIR / "scripts" / "start-pluto.ps1").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def bridge_script_has(token: str) -> bool:
    """설치된 시작 스크립트에 해당 문구(매개 변수 이름, 해시 등)가 있는지."""
    return token in bridge_script_text()


def bridge_files_missing_message(names: list[str]) -> str:
    return (
        "브리지 파일이 일부 없습니다: " + ", ".join(names) + "\n\n"
        "실행 중에 백신(Windows 보안 등)이 자동으로 지웠을 가능성이 큽니다. scr-loader.exe 는 게임에 DLL 을 넣어 "
        "실행하는 프로그램이라 백신이 의심 파일로 분류하기도 합니다.\n\n"
        "  1. Windows 보안 > 바이러스 및 위협 방지 > 보호 기록에서 해당 파일이 있는지 보고, 있으면 '장치에서 허용'으로 복원합니다.\n"
        f"  2. 같은 화면의 '바이러스 및 위협 방지 설정 > 제외 추가'에서 {DATA_DIR} 폴더를 제외합니다.\n"
        "  3. '팀전 브리지 받기'를 눌러 브리지 파일을 다시 받습니다."
    )


def _require_files(root: Path, relative_paths: tuple[str, ...], hint: str) -> None:
    missing = [relative for relative in relative_paths if not (root / relative).is_file()]
    if missing:
        raise LauncherError(f"필수 파일이 없습니다: {', '.join(missing)}\n{hint}")


def locate_pluto_root(extract_dir: Path) -> Path:
    dll = next(extract_dir.rglob("pluto.dll"), None)
    if dll is None:
        raise LauncherError("Pluto ZIP에서 pluto.dll 을 찾지 못했습니다.")
    return dll.parent


def prepare_pluto(release: PlutoRelease, on_progress: ProgressCallback) -> Path:
    """Pluto 배포본을 내려받아 SHA-256을 확인하고 staging 폴더에 준비한다."""
    zip_path = DOWNLOAD_DIR / release.zip_name
    cached = (
        zip_path.is_file() and release.zip_sha256 is not None
        and sha256_file(zip_path) == release.zip_sha256
    )
    if cached:
        log.info("Pluto %s: 받아 둔 파일을 재사용합니다.", release.tag)
    else:
        log.info("Pluto %s 다운로드 중 (수백 MB, 시간이 걸립니다)", release.tag)
        download_file(release.zip_url, zip_path, on_progress)

    if release.zip_sha256:
        if sha256_file(zip_path) != release.zip_sha256:
            raise LauncherError("Pluto ZIP의 SHA-256이 릴리스 노트와 다릅니다. 다시 시도하세요.")
        log.info("Pluto ZIP SHA-256 일치")
    else:
        log.warning("릴리스 노트에 SHA-256이 없어 ZIP 검증을 건너뜁니다 (브리지 검증으로 대체).")

    extract_dir = STAGING_DIR / "pluto_extract"
    extract_zip(zip_path, extract_dir)
    root = locate_pluto_root(extract_dir)
    _require_files(root, REQUIRED_PLUTO_FILES, "Pluto ZIP 구성이 예상과 다릅니다.")
    known = SUPPORTED_PLUTO.get(release.tag)
    if known:
        for relative, expected in known.files.items():
            if sha256_file(root / relative) != expected:
                raise LauncherError(f"{relative} 의 SHA-256이 릴리스 노트와 다릅니다.")
    return root


class Transaction:
    """폴더 교체를 기록해 두었다가 실패하면 원래대로 되돌린다."""

    def __init__(self, backup_root: Path):
        self.backup_root = backup_root
        self._replaced: list[tuple[Path, Optional[Path]]] = []  # (대상, 백업 위치)
        shutil.rmtree(backup_root, ignore_errors=True)
        backup_root.mkdir(parents=True)

    def replace(self, target: Path, new_dir: Path, preserve_globs: tuple[str, ...] = ()) -> None:
        backup: Optional[Path] = None
        if target.exists():
            for pattern in preserve_globs:
                for item in target.glob(pattern):
                    if item.is_dir():
                        shutil.copytree(item, new_dir / item.name, dirs_exist_ok=True)
            backup = self.backup_root / target.name
            shutil.move(str(target), str(backup))
        shutil.move(str(new_dir), str(target))
        self._replaced.append((target, backup))

    def rollback(self) -> None:
        for target, backup in reversed(self._replaced):
            shutil.rmtree(target, ignore_errors=True)
            if backup is not None:
                shutil.move(str(backup), str(target))
        self._replaced.clear()

    def commit(self) -> None:
        shutil.rmtree(self.backup_root, ignore_errors=True)
        self._replaced.clear()


def explain_verify_failure(output: str) -> str:
    """검증 실패 출력에서 원인을 구분해 사용자용 메시지를 만든다."""
    message = "브리지 검증에 실패하여 이전 상태로 복구했습니다.\n"
    if has_failure_marker(output):
        message += "게임 버전 또는 Pluto 모델이 현재 브리지의 지원 범위와 다를 수 있습니다.\n"
    elif output.startswith("PowerShell이 브리지의 시작 스크립트를 찾지 못했습니다"):
        return message + "\n" + output
    elif "Missing bin/" in output:
        gone = [f"bin/{name}" for name in re.findall(r"Missing bin/(.+?)\. Run scripts", output)]
        return message + "\n" + bridge_files_missing_message(gone or ["bin/"]) + "\n\n" + tail_lines(output)
    else:
        message += "검증 스크립트가 정상적으로 실행되지 않았습니다. 아래 출력을 확인하세요.\n"
    return message + "\n" + tail_lines(output)


def install_pluto(config: Config, pluto_release: PlutoRelease, on_progress: ProgressCallback) -> None:
    """Pluto 배포본을 교체하고 검증한다. 검증에 실패하면 이전 상태로 복구한다."""
    if not config.starcraft_exe:
        raise LauncherError("StarCraft 경로를 먼저 설정하세요.")
    if not has_custom_bridge():
        raise LauncherError(
            "팀전 브리지가 아직 설치되지 않았습니다.\n먼저 '처음 설치'를 누르세요. "
            "(브리지와 Pluto 는 서로 있어야 검증할 수 있어서 함께 설치합니다.)")
    if missing_bridge_files():
        raise LauncherError(bridge_files_missing_message(missing_bridge_files()))
    known_pluto = SUPPORTED_PLUTO.get(pluto_release.tag)
    if known_pluto and bridge_script_text() and not bridge_script_has(known_pluto.files["pluto.dll"]):
        raise LauncherError(
            f"설치된 브리지가 Pluto {pluto_release.tag} 를 아직 지원하지 않습니다.\n\n"
            "'팀전 브리지 받기'로 브리지를 먼저 갱신한 뒤 다시 설치하세요. (수백 MB 를 내려받기 전에 확인했으므로 아무것도 바뀌지 않았습니다.)")
    starcraft_exe = Path(config.starcraft_exe)

    shutil.rmtree(STAGING_DIR, ignore_errors=True)
    STAGING_DIR.mkdir(parents=True)
    new_pluto = prepare_pluto(pluto_release, on_progress)

    transaction = Transaction(BACKUP_DIR)
    try:
        transaction.replace(PLUTO_DIR, new_pluto)
        log.info("브리지 호환성 검증 중...")
        ok, output = run_verify(starcraft_exe)
        log_verification(ok, output)
        if not ok:
            raise LauncherError(explain_verify_failure(output))
    except Exception as error:
        transaction.rollback()
        if isinstance(error, OSError):
            raise LauncherError(
                f"파일 교체 중 오류가 발생했습니다. 게임/Pluto가 실행 중이면 종료하세요.\n{error}"
            ) from error
        raise
    finally:
        shutil.rmtree(STAGING_DIR, ignore_errors=True)

    transaction.commit()
    shutil.rmtree(DOWNLOAD_DIR, ignore_errors=True)
    config.pluto_tag = pluto_release.tag
    config.save()
    log.info("완료되었습니다.")


def install_fresh(config: Config, on_progress: ProgressCallback) -> None:
    """처음 설치: 팀전 브리지(내 저장소의 최신 릴리스)와 기본 Pluto 를 한 번에 적용한다.

    브리지는 Pluto 가, Pluto 는 브리지가 있어야 검증할 수 있어서 따로 설치하면 둘 다 검증에서 막힌다.
    그래서 Pluto 를 먼저 자리에 놓고, 브리지를 적용하면서 함께 검증하며, 실패하면 둘 다 되돌린다.
    """
    if not config.starcraft_exe:
        raise LauncherError("StarCraft 경로를 먼저 설정하세요.")
    custom = fetch_custom_release(config.custom_bridge_repo)
    pluto = fetch_pluto_release(DEFAULT_PLUTO_TAG)
    shutil.rmtree(STAGING_DIR, ignore_errors=True)
    STAGING_DIR.mkdir(parents=True)
    new_pluto = prepare_pluto(pluto, on_progress)

    transaction = Transaction(BACKUP_DIR)
    try:
        transaction.replace(PLUTO_DIR, new_pluto)                 # 검증은 브리지를 적용한 뒤에 한다
        install_custom_release(config, custom, on_progress)       # 브리지를 적용하고 Pluto 와 함께 검증한다
    except Exception as error:
        transaction.rollback()
        if isinstance(error, OSError):
            raise LauncherError(f"파일 교체 중 오류가 발생했습니다. 게임/Pluto가 실행 중이면 종료하세요.\n{error}") from error
        raise
    finally:
        shutil.rmtree(STAGING_DIR, ignore_errors=True)
    transaction.commit()
    shutil.rmtree(DOWNLOAD_DIR, ignore_errors=True)
    config.pluto_tag = pluto.tag
    config.save()
    log.info("설치가 끝났습니다.")


def locate_custom_bridge_root(extract_dir: Path) -> Path:
    dll = next(extract_dir.rglob("pluto-scr.dll"), None)
    if dll is None or dll.parent.name != "bin":
        raise LauncherError("선택한 ZIP에서 bin\\pluto-scr.dll 을 찾지 못했습니다. 빌드 결과 ZIP이 맞는지 확인하세요.")
    return dll.parent.parent


def install_custom_bridge(config: Config, bundle_zip: Path) -> None:
    """직접 빌드한 팀전 브리지(bin 2개 + start-pluto.ps1)를 적용한다. 검증 실패 시 이전 상태로 복구한다."""
    if not config.starcraft_exe:
        raise LauncherError("StarCraft 경로를 먼저 설정하세요.")
    starcraft_exe = Path(config.starcraft_exe)
    staging = STAGING_DIR / "custom_bridge"
    shutil.rmtree(STAGING_DIR, ignore_errors=True)
    STAGING_DIR.mkdir(parents=True)
    try:
        extract_zip(bundle_zip, staging)
        root = locate_custom_bridge_root(staging)
        _require_files(root, CUSTOM_BRIDGE_FILES, "빌드 결과 ZIP 구성이 예상과 다릅니다.")
        script_text = (root / "scripts" / "start-pluto.ps1").read_text(encoding="utf-8", errors="replace")
        if ALLIES_SWITCH_NAME not in script_text:
            raise LauncherError("이 빌드에는 팀전(-Allies) 지원이 없습니다. 팀전 패치를 적용해서 다시 빌드하세요.")
        digests = {relative: sha256_file(root / relative) for relative in CUSTOM_BRIDGE_FILES}
        for relative, digest in digests.items():
            log.debug("  %s SHA-256: %s", relative, digest)

        shutil.rmtree(CUSTOM_BRIDGE_BACKUP_DIR, ignore_errors=True)
        CUSTOM_BRIDGE_BACKUP_DIR.mkdir(parents=True)
        had_marker = has_custom_bridge()
        existing = [relative for relative in CUSTOM_BRIDGE_FILES if (BRIDGE_DIR / relative).is_file()]
        for relative in existing:
            backup = CUSTOM_BRIDGE_BACKUP_DIR / relative
            backup.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(BRIDGE_DIR / relative, backup)
        marker_backup = CUSTOM_BRIDGE_BACKUP_DIR / "marker.txt"
        if had_marker:
            shutil.copy2(CUSTOM_BRIDGE_MARKER, marker_backup)

        try:
            for relative in CUSTOM_BRIDGE_FILES:
                destination = BRIDGE_DIR / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(root / relative, destination)
            CUSTOM_BRIDGE_MARKER.write_text(
                json.dumps({"applied_at": datetime.now().isoformat(timespec="seconds"),
                            "source_zip": bundle_zip.name, "sha256": digests}, ensure_ascii=False, indent=2),
                encoding="utf-8")
            log.info("커스텀 브리지 호환성 검증 중...")
            ok, output = run_verify(starcraft_exe)
            log_verification(ok, output)
            if not ok:
                raise LauncherError(explain_verify_failure(output))
        except Exception as error:
            for relative in CUSTOM_BRIDGE_FILES:
                destination = BRIDGE_DIR / relative
                if relative in existing:
                    shutil.copy2(CUSTOM_BRIDGE_BACKUP_DIR / relative, destination)
                else:
                    destination.unlink(missing_ok=True)
            if had_marker:
                shutil.copy2(marker_backup, CUSTOM_BRIDGE_MARKER)
            else:
                CUSTOM_BRIDGE_MARKER.unlink(missing_ok=True)
            if isinstance(error, OSError):
                raise LauncherError(f"파일 교체 중 오류가 발생했습니다. 게임이 실행 중이면 종료하세요.\n{error}") from error
            raise
        shutil.rmtree(CUSTOM_BRIDGE_BACKUP_DIR, ignore_errors=True)
        config.custom_bridge_tag = ""  # 수동 적용본은 어느 릴리스인지 알 수 없다.
        config.save()
        log.info("팀전 커스텀 브리지를 적용했습니다.")
    finally:
        shutil.rmtree(STAGING_DIR, ignore_errors=True)


def pluto_dll_variant() -> Optional[str]:
    """설치된 pluto.dll 이 원본인지, 기권 제거 패치본인지 해시로 판별한다."""
    dll = PLUTO_DIR / "pluto.dll"
    if not dll.is_file():
        return None
    digest = sha256_file(dll)
    if digest == PLUTO_DLL_ORIGINAL_SHA256:
        return "original"
    if digest == NO_RESIGN_SHA256:
        return "no_resign"
    if any(digest == release.files["pluto.dll"] for release in SUPPORTED_PLUTO.values() if release.resign_env):
        return "resign_env"   # 패치 없이 BWRL_RESIGN_THRESHOLD 로 기권을 끄는 릴리스
    return "unknown"


def apply_no_resign_patch(config: Config) -> None:
    """원본 pluto.dll 을 검증한 뒤 기권 판단 비교값 4바이트를 바꾼다. 검증 실패 시 원본으로 되돌린다."""
    if not config.starcraft_exe:
        raise LauncherError("StarCraft 경로를 먼저 설정하세요.")
    dll = PLUTO_DIR / "pluto.dll"
    backup = PLUTO_DIR / PLUTO_DLL_BACKUP_NAME
    original = dll.read_bytes()
    if hashlib.sha256(original).hexdigest() != PLUTO_DLL_ORIGINAL_SHA256:
        raise LauncherError("설치된 pluto.dll 이 CoG 2026 원본이 아니어서 패치하지 않았습니다.")
    window = original[NO_RESIGN_PATCH_OFFSET:NO_RESIGN_PATCH_OFFSET + len(NO_RESIGN_ORIGINAL_BYTES)]
    if window != NO_RESIGN_ORIGINAL_BYTES:
        raise LauncherError("pluto.dll 의 해당 위치 코드가 예상과 달라 패치하지 않았습니다.")
    patched = bytearray(original)
    patched[NO_RESIGN_PATCH_OFFSET:NO_RESIGN_PATCH_OFFSET + len(NO_RESIGN_PATCHED_BYTES)] = NO_RESIGN_PATCHED_BYTES
    if hashlib.sha256(patched).hexdigest() != NO_RESIGN_SHA256:
        raise LauncherError("패치 결과의 해시가 예상과 달라 적용하지 않았습니다.")
    if not backup.is_file():
        backup.write_bytes(original)
    try:
        temp = dll.with_name("pluto.dll.tmp")
        temp.write_bytes(bytes(patched))
        os.replace(temp, dll)
        log.info("기권 코드 제거 패치 적용 (SHA-256 %s)", NO_RESIGN_SHA256[:12])
        log.info("브리지 호환성 검증 중...")
        ok, output = run_verify(Path(config.starcraft_exe))
        log_verification(ok, output)
        if not ok:
            raise LauncherError(
                "패치 후 검증에 실패하여 원본 pluto.dll 로 되돌렸습니다.\n"
                "패치 해시를 허용하는 팀전 브리지(v9 이상)가 필요합니다.\n\n" + tail_lines(output))
    except Exception:
        dll.write_bytes(original)
        raise


def restore_original_dll(config: Config) -> None:
    dll = PLUTO_DIR / "pluto.dll"
    backup = PLUTO_DIR / PLUTO_DLL_BACKUP_NAME
    if backup.is_file() and hashlib.sha256(backup.read_bytes()).hexdigest() == PLUTO_DLL_ORIGINAL_SHA256:
        source = backup.read_bytes()
    else:
        current = dll.read_bytes()
        if hashlib.sha256(current).hexdigest() != NO_RESIGN_SHA256:
            raise LauncherError("백업이 없고 현재 파일도 패치본이 아니어서 되돌릴 수 없습니다. 'Pluto 버전 선택…'으로 다시 설치하세요.")
        restored = bytearray(current)
        restored[NO_RESIGN_PATCH_OFFSET:NO_RESIGN_PATCH_OFFSET + len(NO_RESIGN_ORIGINAL_BYTES)] = NO_RESIGN_ORIGINAL_BYTES
        source = bytes(restored)
    if hashlib.sha256(source).hexdigest() != PLUTO_DLL_ORIGINAL_SHA256:
        raise LauncherError("복원할 원본의 해시가 맞지 않습니다. 'Pluto 버전 선택…'으로 다시 설치하세요.")
    temp = dll.with_name("pluto.dll.tmp")
    temp.write_bytes(source)
    os.replace(temp, dll)
    backup.unlink(missing_ok=True)
    log.info("원본 pluto.dll 로 되돌렸습니다.")
    if config.starcraft_exe:
        ok, output = run_verify(Path(config.starcraft_exe))
        log_verification(ok, output)


def sync_no_resign(config: Config, want_no_resign: bool) -> Optional[str]:
    """'기권하지 않음' 체크에 맞춰 기존 버전(cog2026)의 기권 코드 패치를 적용하거나 되돌린다.

    돌려주는 값은 한 일(\"apply\" / \"restore\")이고, 할 일이 없으면 None 이다.
    v2.0 은 파일을 건드리지 않고 환경 변수(-NoResign)로 처리하므로 여기서는 아무것도 하지 않는다.
    """
    variant = pluto_dll_variant()
    if want_no_resign and variant == "original":
        apply_no_resign_patch(config)
        return "apply"
    if not want_no_resign and variant == "no_resign":
        restore_original_dll(config)
        return "restore"
    return None


def fetch_custom_release(repo: str) -> CustomRelease:
    """저장소의 최신 릴리스에서 팀전 브리지 ZIP 정보를 조회한다 (로그인 불필요)."""
    try:
        data = http_get_json(f"{GITHUB_API}/{repo}/releases/latest")
    except LauncherError as error:
        raise LauncherError(
            f"팀전 브리지 릴리스를 찾지 못했습니다 ({repo}).\n"
            f"GitHub Actions 빌드가 성공해서 Releases에 올라갔는지 확인하세요.\n{error}") from error
    asset = next((item for item in data.get("assets", []) if item["name"] == CUSTOM_BRIDGE_ASSET), None)
    if asset is None:
        raise LauncherError(f"최신 릴리스({data.get('tag_name')})에 {CUSTOM_BRIDGE_ASSET} 가 없습니다.")
    digest = asset.get("digest") or ""
    return CustomRelease(
        tag=data["tag_name"], name=asset["name"], url=asset["browser_download_url"],
        size_mb=round(asset.get("size", 0) / (1024 * 1024)),
        sha256=digest.split(":", 1)[1].lower() if digest.startswith("sha256:") else None,
    )


def install_custom_release(config: Config, release: CustomRelease, on_progress: ProgressCallback) -> None:
    zip_path = DOWNLOAD_DIR / f"custom-{release.tag}.zip"
    log.info("팀전 브리지 다운로드 중 (%s)", release.tag)
    download_file(release.url, zip_path, on_progress)
    try:
        if release.sha256 and sha256_file(zip_path) != release.sha256:
            raise LauncherError("내려받은 팀전 브리지의 SHA-256이 GitHub 릴리스 정보와 다릅니다. 다시 시도하세요.")
        install_custom_bridge(config, zip_path)
    finally:
        zip_path.unlink(missing_ok=True)
    config.custom_bridge_tag = release.tag
    config.save()


def pull_custom_bridge(config: Config, on_progress: ProgressCallback) -> str:
    """저장소의 최신 팀전 브리지를 받아 적용하고 릴리스 이름을 돌려준다."""
    release = fetch_custom_release(config.custom_bridge_repo)
    install_custom_release(config, release, on_progress)
    return release.tag


# ============================================================
# 5. 검증 / 실행
# ============================================================
def option_summary(ally_view_label: str = DEFAULT_ALLY_VIEW_LABEL, team_stats_label: str = DEFAULT_TEAM_STATS_LABEL,
                   no_resign: bool = False) -> list[str]:
    """선택한 옵션을 짧은 구절로 (안내창과 로그가 함께 쓴다)."""
    parts = [ALLY_VIEWS[ally_view_label][1]]
    team = TEAM_STATS_MODES[team_stats_label][1]
    if team:
        parts.append(team)
    if no_resign:
        parts.append("기권 끔")
    return parts


def guide_for(mode: LaunchMode, ally_view_label: str = DEFAULT_ALLY_VIEW_LABEL,
              team_stats_label: str = DEFAULT_TEAM_STATS_LABEL, no_resign: bool = False) -> str:
    """실행 후 안내문: 진행 순서 세 줄과, 단축키·선택한 옵션을 한 줄로 요약한다."""
    summary = " · ".join(["F9: 일시정지/재개", *option_summary(ally_view_label, team_stats_label, no_resign)])
    return mode.guide + "\n\n" + summary


def _script_args(starcraft_exe: Path) -> list[str]:
    """start-pluto.ps1 호출의 공통 앞부분 (실행과 호환성 검증이 함께 쓴다)."""
    script = BRIDGE_DIR / "scripts" / "start-pluto.ps1"
    return [
        "powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script),
        "-StarCraft", str(starcraft_exe),
        "-Pluto", str(PLUTO_DIR / "pluto.dll"),
    ]


def build_start_args(starcraft_exe: Path, mode: LaunchMode, speed_ms: Optional[int],
                     draw_graph: bool, ally_view_label: str = DEFAULT_ALLY_VIEW_LABEL,
                     team_stats_label: str = DEFAULT_TEAM_STATS_LABEL, no_resign: bool = False) -> list[str]:
    args = [*_script_args(starcraft_exe), *mode.flags]
    if speed_ms is not None and mode.uses_speed:
        args.append(f"-SpeedMs:{speed_ms}")  # 콜론 구문: 음수 값도 안전하게 전달
    if draw_graph:
        args.append("-DrawGraph")
    args += ["-AllyView", ALLY_VIEWS[ally_view_label][0]]
    team_value = TEAM_STATS_MODES[team_stats_label][0]
    if team_value != "off":
        args += ["-TeamStats", team_value]
    if no_resign and bridge_script_has("NoResign"):  # 이 매개 변수를 모르는 이전 브리지에는 넘기지 않는다
        args.append("-NoResign")
    return args


def build_verify_args(starcraft_exe: Path) -> list[str]:
    """호환성 검증용 인자. 팀전 전용 옵션을 넣지 않아 공식 브리지 스크립트로도 검증된다."""
    return [*_script_args(starcraft_exe), "-VerifyOnly"]


def powershell_can_see(path: Path) -> bool:
    """PowerShell(외부 프로세스) 관점에서 파일이 보이는지 확인한다. 확인이 불가능하면 True."""
    environment = {**os.environ, "PLUTO_CHECK_PATH": str(path)}
    try:
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command", "Test-Path -LiteralPath $env:PLUTO_CHECK_PATH"],
            capture_output=True, timeout=60, env=environment, **hidden_process_options(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return True
    return result.stdout.strip().lower() == b"true"


def run_verify(starcraft_exe: Path) -> tuple[bool, str]:
    """브리지의 -VerifyOnly 로 게임/Pluto 파일 호환성을 확인한다 (게임은 실행하지 않음)."""
    script = BRIDGE_DIR / "scripts" / "start-pluto.ps1"
    if script.is_file() and not powershell_can_see(script):
        return False, SCRIPT_INVISIBLE_MESSAGE.format(path=script)
    args = build_verify_args(starcraft_exe)
    try:
        result = subprocess.run(
            args, cwd=BRIDGE_DIR, capture_output=True, timeout=180, **hidden_process_options()
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return False, f"검증을 실행하지 못했습니다: {error}"
    output = decode_output(result.stdout + result.stderr).strip()
    return result.returncode == 0 and not has_failure_marker(output), output


def launch_pluto(starcraft_exe: Path, mode: LaunchMode, speed_ms: Optional[int],
                 draw_graph: bool, ally_view_label: str = DEFAULT_ALLY_VIEW_LABEL,
                 team_stats_label: str = DEFAULT_TEAM_STATS_LABEL, no_resign: bool = False) -> None:
    args = build_start_args(starcraft_exe, mode, speed_ms, draw_graph, ally_view_label, team_stats_label, no_resign)
    log.debug("Pluto 실행 인자: %s", " ".join(args[6:]))
    log.info("Pluto 실행: %s", " · ".join([mode.label.split(" (")[0], *option_summary(ally_view_label, team_stats_label, no_resign)]))
    with LAUNCH_LOG_PATH.open("wb") as out:
        process = subprocess.Popen(
            args, cwd=BRIDGE_DIR, stdout=out, stderr=subprocess.STDOUT, **hidden_process_options()
        )
    try:
        process.wait(timeout=EARLY_EXIT_WAIT_SEC)
    except subprocess.TimeoutExpired:
        return  # 계속 실행 중이면 정상
    output = decode_output(LAUNCH_LOG_PATH.read_bytes())
    if process.returncode != 0 or has_failure_marker(output):
        raise LauncherError(f"Pluto 실행에 실패했습니다.\n\n{tail_lines(output)}")



def collect_logs(config: Config) -> tuple[Optional[Path], list[str]]:
    """진단에 필요한 로그를 한 ZIP 으로 모은다. (ZIP 경로, ZIP 안의 파일 이름들)

    pluto.log 는 판마다 덮어쓰이므로, 모아 두면 그 판의 기록을 보관하는 효과도 있다.
    모을 파일이 하나도 없으면 (None, []) 를 돌려준다.
    """
    sources: list[tuple[str, Path]] = []
    if LOG_PATH.is_file():
        sources.append(("launcher/launcher.log", LOG_PATH))
    if LAUNCH_LOG_PATH.is_file():
        sources.append(("launcher/last_launch.log", LAUNCH_LOG_PATH))
    for runtime in sorted(BRIDGE_DIR.glob("runtime*")):
        for log_file in sorted(runtime.glob("*.log")):
            sources.append((f"bridge/{runtime.name}/{log_file.name}", log_file))
    if config.starcraft_exe:
        exe_dir = Path(config.starcraft_exe).parent
        for name in ("pluto.log", "pluto_infer.log"):
            for folder in (exe_dir, exe_dir.parent):   # x86 폴더 또는 그 위의 StarCraft 폴더
                candidate = folder / name
                if candidate.is_file():
                    sources.append((f"pluto/{name}", candidate))
                    break
    sources = [(arcname, path) for arcname, path in sources if path.stat().st_size <= MAX_LOG_BYTES]
    if not sources:
        return None, []
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    zip_path = LOGS_DIR / f"Pluto로그_{datetime.now():%Y%m%d_%H%M%S}.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as bundle:
        for arcname, path in sources:
            bundle.write(path, arcname)
    for old in sorted(LOGS_DIR.glob("Pluto로그_*.zip"))[:-KEEP_LOG_BUNDLES]:
        old.unlink(missing_ok=True)
    return zip_path, [arcname for arcname, _ in sources]


# ============================================================
# 6. GUI
# ============================================================
TRAY_ICON_SIZE = 64


def make_tray_image() -> "Image.Image":
    """트레이 아이콘 그림: 짙은 파란 원 위의 흰색 P (글꼴 없이 도형만으로 그린다)."""
    size = TRAY_ICON_SIZE
    image = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.ellipse((2, 2, size - 3, size - 3), fill=(23, 63, 130, 255))
    draw.rectangle((21, 15, 28, 49), fill="white")                 # P 의 세로 막대
    draw.ellipse((21, 15, 45, 39), outline="white", width=7)       # P 의 둥근 부분
    return image


def create_pystray_icon(title: str, actions: dict) -> Any:
    """pystray 아이콘을 만든다. actions 의 'open'/'quit' 은 인자 없는 함수다."""
    if pystray is None:
        raise RuntimeError("pystray 또는 Pillow 를 사용할 수 없습니다.")
    menu = pystray.Menu(
        pystray.MenuItem("열기", lambda icon, item: actions["open"](), default=True),   # 아이콘을 누르면 열기
        pystray.MenuItem("종료", lambda icon, item: actions["quit"]()),
    )
    return pystray.Icon("PlutoRemasterLauncher", make_tray_image(), title, menu)


class TrayIcon:
    """작업 표시줄 오른쪽 아래 알림 영역(트레이) 아이콘.

    메뉴 콜백은 다른 스레드에서 불리므로 화면을 직접 건드리지 않고 notify(동작 이름)로만 알린다.
    만들지 못하면 active 가 False 로 남고, 런처는 최소화를 평소처럼 처리한다.
    """

    def __init__(self, title: str, notify: Callable[[str], None], factory: Optional[Callable[[str, dict], Any]] = None):
        self._title = title
        self._notify = notify
        self._factory = factory or create_pystray_icon
        self._icon: Any = None

    @property
    def active(self) -> bool:
        return self._icon is not None

    def start(self) -> bool:
        if self._icon is not None:
            return True
        actions = {"open": lambda: self._notify("open"), "quit": lambda: self._notify("quit")}
        try:
            icon = self._factory(self._title, actions)
            icon.run_detached()
        except Exception as error:
            log.warning("트레이 아이콘을 만들지 못했습니다 (최소화는 평소처럼 동작합니다): %s", error)
            return False
        self._icon = icon
        return True

    def stop(self) -> None:
        icon, self._icon = self._icon, None
        if icon is not None:
            try:
                icon.stop()
            except Exception:  # 이미 사라진 아이콘을 닫다가 나는 오류는 종료를 막지 않는다
                pass


class LauncherApp:
    STATUS_ROWS = (
        ("system", "시스템"),
        ("starcraft", "StarCraft"),
        ("bridge", "리마스터 브리지"),
        ("pluto", "Pluto"),
    )

    def __init__(self, root: tk.Tk, tray_factory: Optional[Callable[[str, dict], Any]] = None):
        self.root = root
        self.config = Config.load()
        self.events: "queue.Queue[tuple]" = queue.Queue()
        self.busy = False
        self.status: Optional[Status] = None
        self._online_notice_ack = False  # 온라인 모드 안내는 실행 중 한 번만 확인
        setup_logging(self.events)

        self._build_widgets()
        self._auto_detect_starcraft()
        self.refresh_status()
        self.root.after(POLL_INTERVAL_MS, self._poll_events)
        log.info("%s %s 시작 (데이터 폴더: %s)", APP_NAME, APP_VERSION, DATA_DIR)
        # 최소화하면 작업 표시줄 대신 트레이로 들어간다. 트레이 아이콘을 누르면 다시 열린다.
        self.tray = TrayIcon(f"{APP_NAME} {APP_VERSION}", lambda action: self.events.put(("tray", action)), tray_factory)
        if self.tray.start():
            self.root.bind("<Unmap>", self._on_unmap)

    # ---------- 화면 구성 ----------
    def _build_widgets(self) -> None:
        root = self.root
        root.title(f"{APP_NAME} {APP_VERSION}")
        root.geometry("840x680")
        root.protocol("WM_DELETE_WINDOW", self._on_close)
        root.option_add("*Font", ("Malgun Gothic", 10))
        style = ttk.Style()
        if "vista" in style.theme_names():
            style.theme_use("vista")
        style.configure("Launch.TButton", font=("Malgun Gothic", 12, "bold"))

        main = ttk.Frame(root, padding=12)
        main.pack(fill="both", expand=True)
        main.columnconfigure(0, weight=1)
        main.rowconfigure(6, weight=1)  # 로그 창만 늘어난다

        # 위에서 아래로: 상태 → 경로 → 실행 옵션 → 실행 → 도구 → 진행률 → 로그 → 안내
        self._build_status_frame(main).grid(row=0, column=0, sticky="ew")
        self._build_path_frame(main).grid(row=1, column=0, sticky="ew", pady=(8, 0))
        self._build_options_frame(main).grid(row=2, column=0, sticky="ew", pady=(8, 0))
        self._build_launch_button(main).grid(row=3, column=0, sticky="ew", pady=(10, 0), ipady=6)
        self._build_tools_frame(main).grid(row=4, column=0, sticky="ew", pady=(10, 0))

        self.progress = ttk.Progressbar(main, maximum=100)
        self.progress.grid(row=5, column=0, sticky="ew", pady=(10, 0))

        self.log_text = ScrolledText(main, height=6, state="disabled", wrap="word",   # 로그가 짧아져 여섯 줄이면 충분하다
                                     
                                     font=("Consolas", 9))
        self.log_text.grid(row=6, column=0, sticky="nsew", pady=(8, 0))

        footer = ttk.Label(main, text=FOOTER_NOTICE, foreground=LEVEL_COLORS[UNKNOWN], justify="left")
        footer.grid(row=7, column=0, sticky="ew", pady=(8, 0))
        # 창 너비에 맞춰 줄바꿈 (라벨 폭은 sticky 로 고정되어 있어 되먹임이 없다)
        footer.bind("<Configure>", lambda event, w=footer: w.configure(wraplength=max(200, event.width - 4)))

    def _build_status_frame(self, parent) -> ttk.LabelFrame:
        frame = ttk.LabelFrame(parent, text="상태", padding=8)
        frame.columnconfigure(1, weight=1)
        self.status_labels: dict[str, ttk.Label] = {}
        self.status_captions: dict[str, ttk.Label] = {}
        for row, (key, title) in enumerate(self.STATUS_ROWS):
            caption = ttk.Label(frame, text=title, width=16)
            caption.grid(row=row, column=0, sticky="w")
            label = ttk.Label(frame, text="-")
            label.grid(row=row, column=1, sticky="w")
            self.status_labels[key] = label
            self.status_captions[key] = caption
        return frame

    def _build_path_frame(self, parent) -> ttk.LabelFrame:
        frame = ttk.LabelFrame(parent, text="StarCraft: Remastered 경로 (x86\\StarCraft.exe)", padding=8)
        frame.columnconfigure(0, weight=1)
        self.path_var = tk.StringVar(value=self.config.starcraft_exe)
        ttk.Entry(frame, textvariable=self.path_var, state="readonly").grid(row=0, column=0, sticky="ew")
        ttk.Button(frame, text="찾아보기", command=self._on_browse).grid(row=0, column=1, padx=(8, 0))
        return frame

    def _build_options_frame(self, parent) -> ttk.LabelFrame:
        frame = ttk.LabelFrame(parent, text="실행 옵션", padding=8)
        mode_labels = [mode.label for mode in LAUNCH_MODES]
        mode_label = mode_for_label(self.config.mode_label).label  # 예전 모드 이름은 온라인 여부만 이어받음
        speed_label = (self.config.speed_label
                       if self.config.speed_label in SPEED_PRESETS else DEFAULT_SPEED_LABEL)
        self.mode_var = tk.StringVar(value=mode_label)
        self.speed_var = tk.StringVar(value=speed_label)
        self.draw_var = tk.BooleanVar(value=self.config.draw_graph)
        self.no_resign_var = tk.BooleanVar(value=self.config.no_resign)
        ally_label = (self.config.ally_view_label
                      if self.config.ally_view_label in ALLY_VIEWS else DEFAULT_ALLY_VIEW_LABEL)
        self.ally_view_var = tk.StringVar(value=ally_label)
        team_label = (self.config.team_stats_label
                      if self.config.team_stats_label in TEAM_STATS_MODES else DEFAULT_TEAM_STATS_LABEL)
        self.team_stats_var = tk.StringVar(value=team_label)
        self.team_open = tk.BooleanVar(value=False)
        self.team_header = tk.StringVar()

        frame.columnconfigure(1, weight=1)  # 오른쪽 입력칸이 같은 너비로 늘어난다

        def add_row(parent_frame, row: int, caption: str) -> ttk.Label:
            label = ttk.Label(parent_frame, text=caption, width=13)
            label.grid(row=row, column=0, sticky="w", pady=3)
            return label

        add_row(frame, 0, "실행 모드")
        ttk.Combobox(frame, textvariable=self.mode_var, values=mode_labels,
                     state="readonly").grid(row=0, column=1, sticky="ew", padx=(8, 0), pady=3)
        self.speed_caption = add_row(frame, 1, "게임 속도")   # 온라인에서는 게임이 속도를 관리하므로 숨긴다
        self.speed_combo = ttk.Combobox(frame, textvariable=self.speed_var, values=list(SPEED_PRESETS),
                                        state="readonly")
        self.speed_combo.grid(row=1, column=1, sticky="ew", padx=(8, 0), pady=3)
        add_row(frame, 2, "표시")
        checks = ttk.Frame(frame)
        checks.grid(row=2, column=1, sticky="w", padx=(8, 0), pady=3)
        ttk.Checkbutton(checks, text="승률 그래프 표시",
                        variable=self.draw_var).grid(row=0, column=0, sticky="w", padx=(0, 18))
        ttk.Checkbutton(checks, text="기권하지 않음",
                        variable=self.no_resign_var).grid(row=0, column=1, sticky="w")

        # 팀전 옵션: 실험 결과가 정리되어 평소엔 접어 두고, 접힌 상태에서도 현재 값은 한 줄로 보여준다.
        self.team_toggle = ttk.Checkbutton(frame, textvariable=self.team_header, variable=self.team_open,
                                           style="Toolbutton", command=self._toggle_team_options)
        self.team_toggle.grid(row=3, column=0, columnspan=2, sticky="w", pady=(6, 0))
        self.team_body = ttk.Frame(frame)
        self.team_body.columnconfigure(1, weight=1)
        add_row(self.team_body, 0, "아군 표시")
        self.ally_view_combo = ttk.Combobox(self.team_body, textvariable=self.ally_view_var, values=list(ALLY_VIEWS),
                                            state="readonly")
        self.ally_view_combo.grid(row=0, column=1, sticky="ew", padx=(8, 0), pady=3)
        add_row(self.team_body, 1, "팀 전력 합산")
        self.team_stats_combo = ttk.Combobox(self.team_body, textvariable=self.team_stats_var, values=list(TEAM_STATS_MODES),
                                             state="readonly")
        self.team_stats_combo.grid(row=1, column=1, sticky="ew", padx=(8, 0), pady=3)
        self.team_body.grid(row=4, column=0, columnspan=2, sticky="ew")
        self.team_body.grid_remove()

        for variable in (self.mode_var, self.speed_var, self.draw_var, self.ally_view_var, self.team_stats_var,
                         self.no_resign_var):
            variable.trace_add("write", lambda *_: self._on_options_changed())
        self._apply_mode_to_speed_widget()
        self._update_team_header()
        return frame

    def _build_launch_button(self, parent) -> ttk.Button:
        self.btn_launch = ttk.Button(parent, text="▶  Pluto 실행", style="Launch.TButton",
                                     command=self._on_launch)
        return self.btn_launch

    def _build_tools_frame(self, parent) -> ttk.LabelFrame:
        """도구: 평소에 쓰는 버튼과 '더보기'. '처음 설치'는 설치가 필요할 때만 맨 위 줄에 나타난다."""
        frame = ttk.LabelFrame(parent, text="도구", padding=6)
        for column in range(5):
            frame.columnconfigure(column, weight=1, uniform="tools")

        def button(text, command, row, column, span=1) -> ttk.Button:
            widget = ttk.Button(frame, text=text, command=command)
            widget.grid(row=row, column=column, columnspan=span, sticky="ew", padx=2, pady=2)
            return widget

        self.btn_install = button("처음 설치 (브리지 + Pluto)", self._on_install, 0, 0, span=5)
        self.btn_pull = button("팀전 브리지 받기", self._on_pull_custom_bridge, 1, 0, span=1)
        self.btn_pick = button("Pluto 버전 선택…", self._on_pick_release, 1, 1, span=1)
        self.btn_logs = button("로그 모으기", self._on_collect_logs, 1, 2, span=1)
        # 자주 쓰지 않는 기능은 메뉴로 모은다
        self.more_button = ttk.Menubutton(frame, text="더보기 ▾")
        self.more_menu = tk.Menu(self.more_button, tearoff=0)
        self.more_menu.add_command(label="ZIP으로 브리지 적용…", command=self._on_apply_custom_bridge)
        self.more_menu.add_command(label="호환성 검증", command=self._on_verify)
        self.more_button.configure(menu=self.more_menu)
        self.more_button.grid(row=1, column=3, columnspan=2, sticky="ew", padx=2, pady=2)
        return frame

    # ---------- 상태 갱신 ----------
    def refresh_status(self) -> None:
        self.status = compute_status(self.config)
        self._render_status()
        self.path_var.set(self.config.starcraft_exe)
        self._update_button_states()
        self._fit_window()

    def _fit_window(self) -> None:
        """내용이 잘리지 않도록 창의 최소 크기를 지금 필요한 크기에 맞추고, 모자라면 키운다."""
        self.root.update_idletasks()
        width, height = self.root.winfo_reqwidth(), self.root.winfo_reqheight()
        self.root.minsize(width, height)
        if self.root.winfo_width() < width or self.root.winfo_height() < height:
            self.root.geometry(f"{max(self.root.winfo_width(), width)}x{max(self.root.winfo_height(), height)}")

    def _render_status(self) -> None:
        for key, _ in self.STATUS_ROWS:
            row: StatusRow = getattr(self.status, key)
            self.status_labels[key].configure(text=f"● {row.text}", foreground=LEVEL_COLORS[row.level])
        # 시스템 행(64비트·AVX2·코어 수)은 문제가 있을 때만 보인다
        for widget in (self.status_captions["system"], self.status_labels["system"]):
            if self.status.system.level == OK:
                widget.grid_remove()
            else:
                widget.grid()

    def _update_button_states(self) -> None:
        status = self.status
        # 브리지를 새로 까는 버튼은 브리지가 망가져 있어도(파일 삭제 등) 눌려야 하므로 Pluto만 있으면 된다.
        pluto_ready = status.pluto.level != BAD
        allowed = {
            self.btn_install: status.can_install,
            self.btn_pick: status.can_install and status.installed,
            self.btn_pull: status.can_install and pluto_ready,
            self.btn_launch: status.can_launch,
        }
        for button, is_allowed in allowed.items():
            button.configure(state="normal" if is_allowed and not self.busy else "disabled")
        # '처음 설치'는 실행할 수 있는 상태가 되면 사라진다
        if status.installed:
            self.btn_install.grid_remove()
        else:
            self.btn_install.grid()
        # 더보기 메뉴
        self.more_button.configure(state="disabled" if self.busy else "normal")
        self.more_menu.entryconfigure(0, state="normal" if status.can_install and pluto_ready and not self.busy else "disabled")
        self.more_menu.entryconfigure(1, state="normal" if status.can_install and status.installed and not self.busy else "disabled")

    def set_busy(self, busy: bool) -> None:
        self.busy = busy
        self._update_button_states()

    # ---------- 설정 ----------
    def _current_mode(self) -> LaunchMode:
        return mode_for_label(self.mode_var.get())

    def _apply_mode_to_speed_widget(self) -> None:
        """게임 속도는 오프라인에서만 의미가 있으므로 온라인에서는 줄 자체를 숨긴다."""
        uses_speed = self._current_mode().uses_speed
        for widget in (self.speed_caption, self.speed_combo):
            if uses_speed:
                widget.grid()
            else:
                widget.grid_remove()

    def _update_team_header(self) -> None:
        arrow = "▾" if self.team_open.get() else "▸"
        summary = " · ".join(option_summary(self.ally_view_var.get(), self.team_stats_var.get()))
        self.team_header.set(f"{arrow} 팀전 옵션  ({summary})")

    def _toggle_team_options(self) -> None:
        if self.team_open.get():
            self.team_body.grid()
        else:
            self.team_body.grid_remove()
        self._update_team_header()
        self._fit_window()

    def _on_options_changed(self) -> None:
        self._apply_mode_to_speed_widget()
        self._update_team_header()
        self._save_options()
        self._fit_window()

    def _confirm_online_notice(self) -> bool:
        if not self._online_notice_ack:
            self._online_notice_ack = messagebox.askokcancel(APP_NAME, ONLINE_NOTICE)
        return self._online_notice_ack

    def _save_options(self) -> None:
        self.config.mode_label = self.mode_var.get()
        self.config.speed_label = self.speed_var.get()
        self.config.draw_graph = self.draw_var.get()
        self.config.ally_view_label = self.ally_view_var.get()
        self.config.team_stats_label = self.team_stats_var.get()
        self.config.no_resign = self.no_resign_var.get()
        self.config.save()

    def _auto_detect_starcraft(self) -> None:
        if self.config.starcraft_exe and Path(self.config.starcraft_exe).is_file():
            return
        found = find_starcraft_exe()
        if found:
            self.config.starcraft_exe = str(found)
            self.config.save()
            log.info("StarCraft 경로를 자동으로 찾았습니다: %s", found)
        else:
            log.info("StarCraft 경로를 찾지 못했습니다. '찾아보기'로 직접 지정하세요.")

    def _on_browse(self) -> None:
        selected = filedialog.askopenfilename(
            title="x86 폴더의 StarCraft.exe 선택", filetypes=[("StarCraft.exe", "StarCraft.exe")]
        )
        if not selected:
            return
        exe = Path(selected)
        if exe.name.lower() != "starcraft.exe" or exe.parent.name.lower() != "x86":
            messagebox.showwarning(
                APP_NAME, "리마스터 설치 폴더의 x86\\StarCraft.exe 를 선택하세요.\n"
                          "(x86_64 폴더의 파일은 사용할 수 없습니다.)"
            )
            return
        self.config.starcraft_exe = str(exe)
        self.config.save()
        self.refresh_status()

    # ---------- 백그라운드 작업 ----------
    def _progress(self, fraction: float) -> None:
        self.events.put(("progress", fraction))

    def run_task(self, task: Callable[[], object],
                 on_success: Optional[Callable[[object], None]] = None) -> None:
        """task를 별도 스레드에서 실행한다. on_success는 UI 스레드에서 호출된다."""
        if self.busy:
            return
        self.set_busy(True)

        def worker() -> None:
            try:
                outcome = ("success", on_success, task())
            except LauncherError as error:
                log.error("%s", error)
                outcome = ("error", str(error))
            except Exception as error:  # noqa: BLE001 - 최상위 안전망
                log.error("예기치 못한 오류\n%s", traceback.format_exc())
                outcome = ("error", f"예기치 못한 오류가 발생했습니다: {error}\n"
                                    "자세한 내용은 '런처 로그'를 확인하세요.")
            self.events.put(("done", outcome))

        threading.Thread(target=worker, daemon=True).start()

    def _poll_events(self) -> None:
        while True:
            try:
                kind, payload = self.events.get_nowait()
            except queue.Empty:
                break
            if kind == "log":
                self._append_log(payload)
            elif kind == "progress":
                self.progress["value"] = payload * 100
            elif kind == "done":
                self._finish_task(payload)
            elif kind == "tray":
                self._on_tray(payload)
        self.root.after(POLL_INTERVAL_MS, self._poll_events)

    def _finish_task(self, outcome: tuple) -> None:
        self.busy = False
        self.progress["value"] = 0
        self.refresh_status()
        if outcome[0] == "error":
            messagebox.showerror(APP_NAME, outcome[1])
        elif outcome[1] is not None:
            outcome[1](outcome[2])

    def _append_log(self, message: str) -> None:
        self.log_text.configure(state="normal")
        self.log_text.insert("end", message + "\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    # ---------- 버튼 동작 ----------
    def _on_install(self) -> None:
        if not messagebox.askyesno(APP_NAME, install_notice(self.config.custom_bridge_repo)):
            return
        self.run_task(
            lambda: install_fresh(self.config, self._progress),
            on_success=lambda _: messagebox.showinfo(APP_NAME, "설치가 완료되었습니다."),
        )

    def _on_pick_release(self) -> None:
        self.run_task(fetch_pluto_releases, on_success=self._show_release_dialog)

    def _release_state(self, release: PlutoRelease) -> str:
        states = []
        if release.tag == self.config.pluto_tag:
            states.append("설치됨")
        known = SUPPORTED_PLUTO.get(release.tag)
        if known:
            states.append("브리지 지원 확인됨" if known.verified else "브리지 지원(실험, 게임 미검증)")
        if release.prerelease:
            states.append("프리릴리스")
        return ", ".join(states)

    def _show_release_dialog(self, releases: list[PlutoRelease]) -> None:
        dialog = tk.Toplevel(self.root)
        dialog.title("Pluto 버전 선택")
        dialog.geometry("700x400")
        dialog.transient(self.root)
        try:
            dialog.grab_set()
        except tk.TclError:
            pass  # 일부 환경에서는 창이 보이기 전에 grab 할 수 없음 (동작에는 영향 없음)

        ttk.Label(
            dialog, justify="left", wraplength=660,
            text=(f"GitHub({PLUTO_REPO})에 올라온 릴리스 목록입니다.\n"
                  "브리지가 지원하지 않는 버전은 설치 후 검증에서 실패하며, 이 경우 이전 버전으로 자동 복구됩니다."),
        ).pack(anchor="w", padx=12, pady=(12, 6))

        columns = (("tag", "버전", 190), ("date", "게시일", 90), ("engine", "엔진(추정)", 80),
                   ("size", "크기", 70), ("state", "상태", 190))
        tree = ttk.Treeview(dialog, columns=[key for key, _, _ in columns], show="headings",
                            selectmode="browse", height=10)
        for key, title, width in columns:
            tree.heading(key, text=title)
            tree.column(key, width=width, anchor="w")
        releases_by_id: dict[str, PlutoRelease] = {}
        for index, release in enumerate(releases):
            item_id = str(index)
            releases_by_id[item_id] = release
            tree.insert("", "end", iid=item_id, values=(
                release.tag, release.published, release.engine or "?",
                f"{release.size_mb} MB", self._release_state(release),
            ))
        tree.pack(fill="both", expand=True, padx=12)

        def install_selected() -> None:
            selection = tree.selection()
            if not selection:
                messagebox.showinfo(APP_NAME, "설치할 버전을 선택하세요.", parent=dialog)
                return
            release = releases_by_id[selection[0]]
            dialog.destroy()
            self._install_selected_release(release)

        buttons = ttk.Frame(dialog)
        buttons.pack(fill="x", padx=12, pady=12)
        ttk.Button(buttons, text="선택한 버전 설치", command=install_selected).pack(side="right")
        ttk.Button(buttons, text="닫기", command=dialog.destroy).pack(side="right", padx=(0, 8))

    def _install_selected_release(self, release: PlutoRelease) -> None:
        if release.tag == self.config.pluto_tag:
            messagebox.showinfo(APP_NAME, "이미 설치된 버전입니다.")
            return
        question = f"Pluto {release.tag} ({release.size_mb} MB)를 설치할까요?\n\n"
        known = SUPPORTED_PLUTO.get(release.tag)
        if known is None:
            question += ("이 버전은 브리지 지원이 확인되지 않았습니다.\n"
                         "검증에 실패하면 이전 버전으로 자동 복구됩니다.\n\n")
        elif not known.verified:
            question += ("이 버전은 브리지 지원을 추가했지만 아직 게임 안에서 동작을 확인하지 못했습니다.\n"
                         f"문제가 생기면 'Pluto 버전 선택…'에서 {DEFAULT_PLUTO_TAG} 를 다시 설치하면 됩니다.\n\n")
        question += "용량이 커서 다운로드에 시간이 걸릴 수 있습니다."
        if not messagebox.askyesno(APP_NAME, question):
            return
        self.run_task(
            lambda: install_pluto(self.config, release, self._progress),
            on_success=lambda _: messagebox.showinfo(APP_NAME, f"Pluto {release.tag} 설치가 완료되었습니다."),
        )

    def _on_pull_custom_bridge(self) -> None:
        repo = self.config.custom_bridge_repo
        if not messagebox.askyesno(
            APP_NAME,
            f"GitHub 저장소 {repo} 의 최신 팀전 브리지를 받아 적용합니다.\n\n"
            "직접 만든 저장소인지 확인하세요. 내려받은 실행 파일이 게임에 로드됩니다.\n"
            "적용 후 검증에 실패하면 이전 상태로 자동 복구합니다.\n\n계속할까요?"):
            return
        self.run_task(
            lambda: pull_custom_bridge(self.config, self._progress),
            on_success=lambda tag: messagebox.showinfo(APP_NAME, f"팀전 브리지를 적용했습니다 ({tag})."),
        )

    def _on_apply_custom_bridge(self) -> None:
        selected = filedialog.askopenfilename(
            title="팀전 브리지 빌드 결과 ZIP 선택", filetypes=[("ZIP 파일", "*.zip")])
        if not selected:
            return
        bundle = Path(selected)
        if not messagebox.askyesno(
            APP_NAME,
            f"{bundle.name} 안의 실행 파일(pluto-scr.dll, scr-loader.exe)과 시작 스크립트를 브리지에 적용합니다.\n\n"
            "직접 빌드했거나 출처를 확인한 파일만 선택하세요.\n"
            "적용 후 검증에 실패하면 이전 상태로 자동 복구합니다.\n\n계속할까요?"):
            return
        self.run_task(
            lambda: install_custom_bridge(self.config, bundle),
            on_success=lambda _: messagebox.showinfo(APP_NAME, "팀전 브리지를 적용했습니다. 이제 팀전 모드를 선택할 수 있습니다."),
        )

    def _on_verify(self) -> None:
        exe = Path(self.config.starcraft_exe)

        def show_result(result: tuple[bool, str]) -> None:
            ok, output = result
            log_verification(ok, output)
            if ok:
                messagebox.showinfo(APP_NAME, "검증 통과: 게임·브리지·Pluto 조합이 호환됩니다.")
            else:
                messagebox.showerror(APP_NAME, "검증 실패\n\n" + tail_lines(output))

        self.run_task(lambda: run_verify(exe), on_success=show_result)

    def _on_launch(self) -> None:
        if is_starcraft_running():
            messagebox.showwarning(APP_NAME, "StarCraft가 이미 실행 중입니다. 게임을 종료한 뒤 다시 시도하세요.")
            return
        mode = self._current_mode()
        if not has_custom_bridge():
            messagebox.showwarning(APP_NAME, CUSTOM_BRIDGE_REQUIRED)
            return
        if mode.is_online and not self._confirm_online_notice():
            return
        exe = Path(self.config.starcraft_exe)
        speed_ms = SPEED_PRESETS[self.speed_var.get()]
        draw_graph = self.draw_var.get()
        ally_view_label = self.ally_view_var.get()
        team_stats_label = self.team_stats_var.get()
        no_resign = self.no_resign_var.get()
        variant = pluto_dll_variant()
        # 기존 버전(cog2026)은 기권을 끄려면 pluto.dll 을 고쳐야 하므로 처음 한 번은 확인을 받는다.
        # (v2.0 은 환경 변수로 처리해 파일을 건드리지 않는다. 체크를 끄면 패치는 원래대로 되돌린다.)
        if no_resign and variant == "original" and not messagebox.askyesno(APP_NAME, NO_RESIGN_PATCH_NOTICE):
            return
        guide = guide_for(mode, ally_view_label, team_stats_label, no_resign and variant != "unknown")

        def task() -> None:
            sync_no_resign(self.config, no_resign)
            launch_pluto(exe, mode, speed_ms, draw_graph, ally_view_label, team_stats_label, no_resign)

        self.run_task(task, on_success=lambda _: messagebox.showinfo(APP_NAME, guide))

    def _on_collect_logs(self) -> None:
        """런처·브리지·Pluto 로그를 한 ZIP 으로 모아 그 폴더를 연다 (판마다 덮어쓰이는 pluto.log 도 함께)."""
        try:
            zip_path, names = collect_logs(self.config)
        except OSError as error:
            messagebox.showerror(APP_NAME, f"로그를 모으지 못했습니다.\n{error}")
            return
        if zip_path is None:
            messagebox.showinfo(APP_NAME, "아직 모을 로그가 없습니다. 한 번 실행한 뒤에 다시 눌러 주세요.")
            return
        log.info("로그를 모았습니다 (%d개 파일): %s", len(names), zip_path.name)
        reveal_file(zip_path)

    def _on_unmap(self, event: tk.Event) -> None:
        """최소화하면 작업 표시줄이 아니라 트레이로 보낸다."""
        if event.widget is self.root and self.root.state() == "iconic":
            self.root.withdraw()

    def _show_window(self) -> None:
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()

    def _on_tray(self, action: str) -> None:
        if action == "open":
            self._show_window()
        elif action == "quit":
            self._on_close()

    def _on_close(self) -> None:
        self.tray.stop()
        self._save_options()
        self.root.destroy()


def enable_dpi_awareness() -> None:
    if os.name != "nt":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except (AttributeError, OSError):
        pass


def main() -> None:
    hide_own_console()
    enable_dpi_awareness()
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    root = tk.Tk()
    LauncherApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()

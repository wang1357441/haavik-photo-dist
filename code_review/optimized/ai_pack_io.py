# -*- coding: utf-8 -*-
"""AI 模型包（.pack = zip）的解包与校验 —— 主程序与安装器共用。

为什么要单独一个模块
==================================================================
同一件事有两处要做：
  * 主程序：用户点「下载 AI 模型」/「从本地文件安装 AI 模型包」；
  * 安装器：用户在「选择组件」页勾选「同时安装 AI 组件」。

把解包逻辑抄两份迟早漂移（一边修了 Zip Slip 防护、另一边忘了），所以抽成
这一层共用。**只依赖标准库**：安装器是 32 位进程，也不该为了解个包把
PIL / numpy 拖进 Setup.exe。

安全要点（改之前先读）
==================================================================
  * 防 Zip Slip：成员路径不许绝对路径、盘符、..
  * Windows 长路径：models/onnxruntime/... 嵌套深，加 ``\\\\?\\`` 前缀
  * 杀软锁文件：逐文件解压 + 失败重试（extractall 遇一个失败就整包失败）
  * 解完对 ai_manifest.json 逐文件核体积 —— 少一个都算没装好
"""
from __future__ import annotations

import json
import logging
import os
import time
import zipfile

log = logging.getLogger("haavik.ai_pack")

#: 包内清单文件名（"装好"的标记）。
MANIFEST_NAME = "ai_manifest.json"


def safe_zip_names(names) -> bool:
    """防 Zip Slip：任何成员路径不得以 / 或盘符开头、不得含 ..。"""
    for n in names:
        if not n or n.startswith("/") or n.startswith("\\") \
           or n.startswith("..") or "/../" in n or "\\..\\" in n \
           or (len(n) >= 2 and n[1] == ":"):
            return False
    return True


def extract_all_safe(zf: "zipfile.ZipFile", dest: str, tries: int = 6) -> list:
    """逐文件解压，避免 ``extractall`` 一旦有一个文件出错就整体失败。

    两个真实坑都踩过 / 预判到：
      * **Windows 路径超长（>260 字符）**：``models/onnxruntime/...`` 嵌套很深，
        程序装在桌面深层目录时很容易超长，``extractall`` 会整包失败、被统一报成
        "损坏"。这里给目标目录加 ``\\\\?\\`` 长路径前缀，把上限拉到 ~32k 字符。
      * **杀软在解压瞬间锁文件**：onnxruntime 自带 ``.exe``，Windows Defender 会
        边解压边扫，偶尔锁住某个文件导致 ``OSError``。这里对每个成员失败重试几次，
        给杀软一点时间放手，而不是整包判死。
    """
    bad = []
    for info in zf.infolist():
        name = info.filename
        target = os.path.join(dest, name)
        # 防 Zip Slip 的二次保险（safe_zip_names 已整体校验过）
        if not (target == dest or target.startswith(dest + os.sep)
                or target.startswith(dest + "/")):
            bad.append(name + "(越界)")
            continue
        last = None
        for attempt in range(tries):
            try:
                zf.extract(info, dest)
                break
            except OSError as exc:
                last = exc
                time.sleep(0.3 * (attempt + 1))
        else:
            bad.append(name)
            log.warning("解包成员失败（重试 %d 次）：%s -> %s", tries, name, last)
    return bad


def verify_installed(models_root: str) -> tuple[bool, list]:
    """核对某个 models 目录是否齐全。

    Returns:
        ``(是否齐全, 缺失文件列表)``。

    规则与 ai_ops.check_models 完全一致（那个函数现在只是传入 ``models_dir()``
    调这里）：``ai_manifest.json`` 是"装好"的标记，里面 ``files`` 列出每个权重
    文件的相对路径（与可选的体积）。缺清单 → 判未装；清单在但某个文件缺失或
    体积对不上 → 列进缺失项。
    """
    manifest = os.path.join(models_root, MANIFEST_NAME)
    if not os.path.isfile(manifest):
        return False, [MANIFEST_NAME]
    try:
        with open(manifest, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError) as exc:
        log.warning("AI 清单读不了：%s", exc)
        return False, [MANIFEST_NAME]
    if not isinstance(data, dict) or not isinstance(data.get("files"), list):
        return False, [MANIFEST_NAME]
    missing = []
    for entry in data["files"]:
        rel = str(entry.get("path") or "")
        if not rel:
            continue
        full = os.path.join(models_root, rel)
        if not os.path.isfile(full):
            missing.append(rel)
            continue
        expect = entry.get("size")
        if isinstance(expect, int) and expect > 0:
            try:
                if os.path.getsize(full) != expect:
                    missing.append(rel)
            except OSError:
                missing.append(rel)
    return (len(missing) == 0, missing)


def read_installed_version(models_root: str) -> str:
    """读包内 ai_manifest.json 的 version 字段（读不到返回空串）。"""
    try:
        with open(os.path.join(models_root, MANIFEST_NAME), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return str(data.get("version") or "")
    except (OSError, ValueError):
        return ""


def install_pack(pack_path: str, dest_dir: str) -> tuple[bool, str, str]:
    """把 ``.pack`` 解到 ``dest_dir`` 并校验。

    Returns:
        ``(ok, 人类可读说明, 包内版本号)``；失败时第三项是空串。
    """
    if not os.path.isfile(pack_path):
        return False, "AI 模型包不存在：%s" % pack_path, ""
    dest = os.path.abspath(dest_dir)
    if os.name == "nt" and not dest.startswith("\\\\?\\"):
        dest = "\\\\?\\" + dest
    try:
        with zipfile.ZipFile(pack_path, "r") as zf:
            names = zf.namelist()
            if not safe_zip_names(names):
                return False, "AI 模型包内含非法路径，已拒绝解包（防 Zip Slip）", ""
            os.makedirs(dest, exist_ok=True)
            bad = extract_all_safe(zf, dest)
            if bad:
                return False, "AI 模型包解包失败（文件被占用或杀软拦截）：%s" % (
                    "、".join(bad[:3]) or "未知"), ""
    except (zipfile.BadZipFile, OSError) as exc:
        log.warning("解包 AI 模型失败：%s", exc)
        return False, "AI 模型包损坏，解包失败：%s" % exc, ""

    ok, missing = verify_installed(dest_dir)
    if not ok:
        return False, "AI 模型包解开了但缺文件：%s" % ("、".join(missing) or "未知"), ""
    return True, "AI 模型组件已解包", read_installed_version(dest_dir)

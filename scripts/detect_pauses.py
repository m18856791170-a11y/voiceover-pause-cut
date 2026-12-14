#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
口播停顿检测：用 ffmpeg silencedetect 找出音视频中的静音/空白段。

既可作为命令行工具直接输出 JSON，也可被 cut_pauses.py 导入复用：
    from detect_pauses import probe_media, detect_silences, analyze_volume

只依赖 Python 标准库 + 系统 ffmpeg/ffprobe。
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys

# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------

def _find_bin(name: str) -> str:
    path = shutil.which(name)
    if not path:
        sys.exit(f"[错误] 未找到 {name}，请先安装 ffmpeg（含 ffprobe）并加入 PATH。")
    return path


def run_cmd(cmd, capture=True):
    """运行命令，返回 CompletedProcess；失败时把 stderr 尾部带出。"""
    try:
        return subprocess.run(
            cmd,
            stdout=subprocess.PIPE if capture else None,
            stderr=subprocess.PIPE if capture else None,
            text=True,
        )
    except FileNotFoundError:
        sys.exit(f"[错误] 无法执行命令：{' '.join(cmd)}")


def probe_media(path: str, ffprobe: str = "ffprobe") -> dict:
    """返回时长、是否有视频/音频流、音频编码与采样率等元信息。"""
    if not os.path.isfile(path):
        sys.exit(f"[错误] 输入文件不存在：{path}")

    cmd = [
        ffprobe, "-v", "error", "-print_format", "json",
        "-show_format", "-show_streams", path,
    ]
    proc = run_cmd(cmd)
    if proc.returncode != 0:
        sys.exit(f"[错误] ffprobe 无法读取文件：{path}\n{proc.stderr[-800:]}")

    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        sys.exit("[错误] ffprobe 输出无法解析。")

    streams = data.get("streams", [])
    v = next((s for s in streams if s.get("codec_type") == "video"), None)
    a = next((s for s in streams if s.get("codec_type") == "audio"), None)

    duration = None
    if "format" in data and data["format"].get("duration"):
        duration = float(data["format"]["duration"])
    elif a and a.get("duration"):
        duration = float(a["duration"])
    elif v and v.get("duration"):
        duration = float(v["duration"])

    return {
        "path": os.path.abspath(path),
        "duration": duration,
        "has_video": v is not None,
        "has_audio": a is not None,
        "video": (
            {
                "codec": v.get("codec_name"),
                "width": v.get("width"),
                "height": v.get("height"),
                "r_frame_rate": v.get("r_frame_rate"),
            }
            if v else None
        ),
        "audio": (
            {
                "codec": a.get("codec_name"),
                "sample_rate": int(a["sample_rate"]) if a.get("sample_rate") else None,
                "channels": a.get("channels"),
            }
            if a else None
        ),
    }


def analyze_volume(path: str, ffmpeg: str = "ffmpeg") -> dict:
    """用 volumedetect 取 mean/max 音量，辅助判断噪声阈值是否合适。"""
    cmd = [
        ffmpeg, "-hide_banner", "-i", path,
        "-af", "volumedetect", "-f", "null", "-",
    ]
    proc = run_cmd(cmd)
    err = proc.stderr or ""
    mean = re.search(r"mean_volume:\s*(-?[\d.]+)\s*dB", err)
    peak = re.search(r"max_volume:\s*(-?[\d.]+)\s*dB", err)
    return {
        "mean_db": float(mean.group(1)) if mean else None,
        "max_db": float(peak.group(1)) if peak else None,
    }


# ---------------------------------------------------------------------------
# 静音检测
# ---------------------------------------------------------------------------

_START_RE = re.compile(r"silence_start:\s*(-?[\d.]+)")
_END_RE = re.compile(r"silence_end:\s*(-?[\d.]+)\s*\|\s*silence_duration:\s*([\d.]+)")


def detect_silences(
    path: str,
    noise_db: float = -35.0,
    min_silence: float = 0.5,
    ffmpeg: str = "ffmpeg",
    duration: float = None,
) -> list:
    """
    运行 silencedetect，返回按时间排序的静音段列表。
    每段：{index, start, end, duration, kind}
    kind: head（片头）/ tail（片尾）/ middle（句中）
    结尾未闭合的静音段用总时长补齐。
    """
    cmd = [
        ffmpeg, "-hide_banner", "-nostats", "-i", path,
        "-af", f"silencedetect=noise={noise_db}dB:d={min_silence}",
        "-f", "null", "-",
    ]
    proc = run_cmd(cmd)
    log = proc.stderr or ""

    raw = []
    current_start = None
    for line in log.splitlines():
        if "silence_start" in line:
            m = _START_RE.search(line)
            if m:
                current_start = float(m.group(1))
        elif "silence_end" in line:
            m = _END_RE.search(line)
            if m and current_start is not None:
                end = float(m.group(1))
                dur = float(m.group(2))
                raw.append((current_start, end, dur))
                current_start = None

    # 结尾静音可能只有 start 没有 end
    if current_start is not None and duration is not None:
        end = duration
        raw.append((current_start, end, max(0.0, end - current_start)))

    silences = []
    for i, (start, end, dur) in enumerate(raw):
        start = max(0.0, start)
        end = max(start, end)
        if duration is not None:
            end = min(end, duration)
        dur = end - start
        if dur <= 0:
            continue
        if start <= 0.05:
            kind = "head"
        elif duration is not None and end >= duration - 0.05:
            kind = "tail"
        else:
            kind = "middle"
        silences.append({
            "index": i,
            "start": round(start, 4),
            "end": round(end, 4),
            "duration": round(dur, 4),
            "kind": kind,
        })
    return silences


def build_report(path: str, noise_db: float, min_silence: float,
                 ffmpeg: str = "ffmpeg", ffprobe: str = "ffprobe",
                 with_volume: bool = True) -> dict:
    media = probe_media(path, ffprobe)
    if not media["has_audio"]:
        sys.exit("[错误] 该文件没有音频流，无法检测口播停顿。")

    silences = detect_silences(
        path, noise_db=noise_db, min_silence=min_silence,
        ffmpeg=ffmpeg, duration=media["duration"],
    )

    volume = analyze_volume(path, ffmpeg) if with_volume else {}

    total = media["duration"] or 0.0
    total_silence = sum(s["duration"] for s in silences)
    long_silences = [s for s in silences if s["duration"] >= min_silence]

    # 阈值建议：均值音量往下约 14dB，夹在 [-45, -25] 之间，仅作参考
    suggestion = None
    if volume.get("mean_db") is not None:
        suggestion = round(min(-25.0, max(-45.0, volume["mean_db"] - 14.0)), 1)

    return {
        "input": media["path"],
        "duration": round(total, 3),
        "has_video": media["has_video"],
        "audio": media["audio"],
        "video": media["video"],
        "params": {"noise_db": noise_db, "min_silence": min_silence},
        "volume": volume,
        "noise_db_suggestion": suggestion,
        "silences": silences,
        "stats": {
            "count": len(silences),
            "total_silence": round(total_silence, 3),
            "silence_ratio": round(total_silence / total, 3) if total else 0.0,
            "max_duration": round(max((s["duration"] for s in silences), default=0.0), 3),
            "middle_count": sum(1 for s in silences if s["kind"] == "middle"),
        },
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(
        description="检测口播音视频中的静音/停顿段，输出结构化 JSON。"
    )
    ap.add_argument("input", help="输入视频或音频文件路径")
    ap.add_argument("--noise-db", type=float, default=-35.0,
                    help="静音判定阈值（dB），默认 -35；环境吵可调到 -30，很安静可调 -40")
    ap.add_argument("--min-silence", type=float, default=0.5,
                    help="只报告长于该秒数的静音，默认 0.5")
    ap.add_argument("--json-out", default=None, help="把 JSON 写入文件（默认打印到 stdout）")
    ap.add_argument("--no-volume", action="store_true", help="跳过音量统计，加快速度")
    args = ap.parse_args()

    ffmpeg = _find_bin("ffmpeg")
    ffprobe = _find_bin("ffprobe")

    report = build_report(
        args.input, args.noise_db, args.min_silence,
        ffmpeg=ffmpeg, ffprobe=ffprobe, with_volume=not args.no_volume,
    )
    text = json.dumps(report, ensure_ascii=False, indent=2)

    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as f:
            f.write(text)
        print(f"[完成] 检测报告已写入：{args.json_out}")
        print(f"时长 {report['duration']}s，发现 {report['stats']['count']} 段静音，"
              f"合计 {report['stats']['total_silence']}s。")
    else:
        print(text)


if __name__ == "__main__":
    main()

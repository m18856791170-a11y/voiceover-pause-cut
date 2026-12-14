#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
口播停顿精剪：检测长停顿 -> 智能保留呼吸余量 -> 音视频同步切割拼接 -> 成片 + 报告。

核心连贯性策略：
1. 短停顿（自然句读）默认保留，只删超过 min-cut 的长空白；
2. 每个被删停顿两端保留 pad 秒呼吸余量，避免切掉辅音/尾音；
3. 每个切点音频加极短淡入淡出，消除硬切爆音（click）；
4. 音视频用同一组时间区间 trim + concat，保证口型/声音同步；
5. 夹在两个长停顿之间的极短语音碎片（< merge-gap）一并清除，避免卡顿。

用法：
    # 先出剪辑方案（不渲染），给用户确认
    python3 cut_pauses.py 口播.mp4 --mode plan
    # 确认后直接出片
    python3 cut_pauses.py 口播.mp4 --mode auto
    # 复用检测 JSON，避免重复检测
    python3 cut_pauses.py 口播.mp4 --plan-json detect.json --mode auto
"""

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from detect_pauses import (  # noqa: E402
    _find_bin,
    detect_silences,
    probe_media,
)

# 节奏档位：min_cut=超过多久的停顿才删；pad=每个删除段两端保留的呼吸余量
RHYTHM = {
    "natural": {"min_cut": 0.60, "pad": 0.15, "label": "自然（保留句读，适合口播/播客）"},
    "tight":   {"min_cut": 0.45, "pad": 0.10, "label": "紧凑（适合带货/快节奏短视频）"},
    "compact": {"min_cut": 0.35, "pad": 0.08, "label": "极致紧凑（知识密集/精剪）"},
}

# ---------------------------------------------------------------------------
# 区间计算
# ---------------------------------------------------------------------------

def merge_ranges(ranges, gap=0.001):
    """合并重叠或相邻的 [start, end] 区间，返回有序列表。"""
    if not ranges:
        return []
    rs = sorted((float(a), float(b)) for a, b in ranges if b > a)
    merged = [list(rs[0])]
    for a, b in rs[1:]:
        if a <= merged[-1][1] + gap:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    return [[round(a, 4), round(b, 4)] for a, b in merged]


def subtract_ranges(duration, del_ranges):
    """从 [0, duration] 中减去删除区间，得到保留区间。"""
    keeps = []
    cursor = 0.0
    for a, b in sorted(del_ranges):
        a = max(0.0, a)
        b = min(duration, b)
        if a > cursor + 0.001:
            keeps.append([round(cursor, 4), round(a, 4)])
        cursor = max(cursor, b)
    if cursor < duration - 0.001:
        keeps.append([round(cursor, 4), round(duration, 4)])
    return keeps


def compute_cut_plan(duration, silences, min_cut, pad, merge_gap, keep_edge):
    """
    返回 (keep_ranges, del_ranges, removed_meta)。
    keep_ranges: 最终保留区间（原时间轴）
    del_ranges:  最终删除区间（已合并）
    """
    raw_del = []
    removed_meta = []

    for s in silences:
        a, b, dur = s["start"], s["end"], s["duration"]
        if dur < min_cut:
            continue  # 短停顿保留，维持自然节奏
        if dur <= 2 * pad + 0.02:
            continue  # 太短，pad 后无内容可删，硬删反而突兀

        kind = s.get("kind", "middle")
        if kind == "head" and not keep_edge:
            ds, de = 0.0, max(0.0, b - pad)
        elif kind == "tail" and not keep_edge:
            ds, de = a + pad, duration
        else:
            ds, de = a + pad, b - pad

        if de - ds > 0.02:
            raw_del.append([ds, de])
            removed_meta.append({
                "start": round(ds, 4), "end": round(de, 4),
                "duration": round(de - ds, 4),
                "source_pause": round(dur, 4), "kind": kind,
            })

    del_ranges = merge_ranges(raw_del)

    # 碎片合并：两个长停顿之间夹着的极短语音段，一并删除，避免卡顿/爆音
    for _ in range(5):
        keeps = subtract_ranges(duration, del_ranges)
        fragments = [k for k in keeps if (k[1] - k[0]) < merge_gap]
        if not fragments:
            break
        for k in fragments:
            del_ranges.append(list(k))
        del_ranges = merge_ranges(del_ranges)

    keep_ranges = [k for k in subtract_ranges(duration, del_ranges)
                   if (k[1] - k[0]) > 0.02]
    del_ranges = merge_ranges(del_ranges)

    # 重新生成删除元信息（合并后），标注是否含片头/片尾
    final_removed = []
    for a, b in del_ranges:
        if a <= 0.05:
            kind = "head"
        elif b >= duration - 0.05:
            kind = "tail"
        else:
            kind = "middle"
        final_removed.append({
            "start": a, "end": b, "duration": round(b - a, 4), "kind": kind,
        })

    return keep_ranges, del_ranges, final_removed


def build_timeline(keep_ranges):
    """给保留区间附上成片时间轴上的 new_start/new_end。"""
    out = []
    cursor = 0.0
    for a, b in keep_ranges:
        dur = round(b - a, 4)
        out.append({
            "source_in": a, "source_out": b,
            "new_in": round(cursor, 4), "new_out": round(cursor + dur, 4),
            "duration": dur,
        })
        cursor += dur
    return out


# ---------------------------------------------------------------------------
# ffmpeg 滤镜与渲染
# ---------------------------------------------------------------------------

def build_filter_complex(keep_ranges, has_video, fade_ms):
    """构造 trim/atrim + 微淡入淡出 + concat 的 filter_complex 字符串。"""
    fade = fade_ms / 1000.0
    chains = []
    v_labels = []
    a_labels = []

    for i, (a, b) in enumerate(keep_ranges):
        seg_dur = b - a
        if has_video:
            chains.append(
                f"[0:v]trim=start={a:.4f}:end={b:.4f},setpts=PTS-STARTPTS[v{i}]"
            )
            v_labels.append(f"[v{i}]")

        # 段太短时不加 fade，避免淡入淡出重叠
        if seg_dur >= 2 * fade + 0.02:
            fade_out_st = max(0.0, seg_dur - fade)
            af = (
                f"[0:a]atrim=start={a:.4f}:end={b:.4f},asetpts=PTS-STARTPTS,"
                f"afade=t=in:st=0:d={fade:.4f},"
                f"afade=t=out:st={fade_out_st:.4f}:d={fade:.4f}[a{i}]"
            )
        else:
            af = (
                f"[0:a]atrim=start={a:.4f}:end={b:.4f},asetpts=PTS-STARTPTS[a{i}]"
            )
        chains.append(af)
        a_labels.append(f"[a{i}]")

    n = len(keep_ranges)
    if has_video:
        chains.append(
            "".join(v_labels) + f"concat=n={n}:v=1:a=0[vout]"
        )
    chains.append(
        "".join(a_labels) + f"concat=n={n}:v=0:a=1[aout]"
    )
    return ";".join(chains)


def render(input_path, output_path, keep_ranges, has_video, fade_ms,
           ffmpeg, preset, crf):
    fc = build_filter_complex(keep_ranges, has_video, fade_ms)

    cmd = [ffmpeg, "-y", "-hide_banner", "-nostats", "-i", input_path,
           "-filter_complex", fc]

    if has_video:
        cmd += [
            "-map", "[vout]", "-map", "[aout]",
            "-c:v", "libx264", "-preset", preset, "-crf", str(crf),
            "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k",
            "-movflags", "+faststart",
        ]
    else:
        cmd += ["-map", "[aout]", "-c:a", "aac", "-b:a", "192k"]

    cmd.append(output_path)

    proc = subprocess_run(cmd)
    if proc.returncode != 0:
        tail = (proc.stderr or "")[-2000:]
        sys.exit(f"[错误] ffmpeg 渲染失败：\n{tail}")
    return output_path


def subprocess_run(cmd):
    import subprocess
    return subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def probe_duration(path, ffprobe):
    media = probe_media(path, ffprobe)
    return media["duration"]


# ---------------------------------------------------------------------------
# 报告 / EDL
# ---------------------------------------------------------------------------

def sec_to_tc(t, fps=30):
    """秒 -> HH:MM:SS:FF 时间码，按总帧数换算避免小数舍入误差。"""
    total_frames = int(round(max(0.0, t) * fps))
    h = total_frames // (3600 * fps)
    m = (total_frames % (3600 * fps)) // (60 * fps)
    s = (total_frames % (60 * fps)) // fps
    f = total_frames % fps
    return f"{h:02d}:{m:02d}:{s:02d}:{f:02d}"


def write_report(path, report):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)


def write_text_report(path, r):
    lines = []
    lines.append("=" * 56)
    lines.append("口播停顿精剪报告")
    lines.append("=" * 56)
    lines.append(f"输入文件：{r['input']}")
    lines.append(f"输出文件：{r.get('output', '（未渲染，仅方案）')}")
    lines.append("-" * 56)
    lines.append(f"原始时长：{r['original_duration']:.2f}s")
    lines.append(f"成片时长：{r['output_duration']:.2f}s")
    lines.append(f"删除时长：{r['removed_total']:.2f}s（{r['removed_count']} 段）")
    if r['original_duration']:
        pct = r['removed_total'] / r['original_duration'] * 100
        lines.append(f"压缩比例：{pct:.1f}%")
    lines.append(f"保留片段：{r['kept_count']} 段")
    p = r["params"]
    lines.append("-" * 56)
    lines.append(
        f"参数：节奏={p['rhythm']} 噪声阈值={p['noise_db']}dB "
        f"删除门槛={p['min_cut']}s 呼吸余量={p['pad']}s "
        f"碎片合并={p['merge_gap']}s 淡入淡出={p['fade_ms']}ms"
    )
    lines.append("-" * 56)
    lines.append("删除清单（原时间轴）：")
    for i, d in enumerate(r["removed_ranges"][:50], 1):
        lines.append(
            f"  {i:>2}. {sec_to_tc(d['start'])} -> {sec_to_tc(d['end'])}"
            f"  删 {d['duration']:.2f}s  [{d['kind']}]"
        )
    if len(r["removed_ranges"]) > 50:
        lines.append(f"  … 其余 {len(r['removed_ranges']) - 50} 段见 JSON 报告")
    lines.append("=" * 56)
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def write_edl(path, timeline, fps=30, title="voiceover-pause-cut"):
    events = []
    for i, seg in enumerate(timeline, 1):
        events.append({
            "index": i,
            "source_in": sec_to_tc(seg["source_in"], fps),
            "source_out": sec_to_tc(seg["source_out"], fps),
            "record_in": sec_to_tc(seg["new_in"], fps),
            "record_out": sec_to_tc(seg["new_out"], fps),
            "source_in_sec": seg["source_in"],
            "source_out_sec": seg["source_out"],
            "record_in_sec": seg["new_in"],
            "record_out_sec": seg["new_out"],
        })
    edl = {"title": title, "fps": fps, "events": events}
    with open(path, "w", encoding="utf-8") as f:
        json.dump(edl, f, ensure_ascii=False, indent=2)


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(description="口播停顿精剪：删除长停顿并保持连贯。")
    ap.add_argument("input", help="输入视频或音频文件")
    ap.add_argument("--plan-json", default=None,
                    help="复用 detect_pauses.py 生成的检测 JSON，跳过重复检测")
    ap.add_argument("--out", default=None, help="输出文件路径（默认同目录 *_cut.mp4/.m4a）")
    ap.add_argument("--report", default=None, help="JSON 报告路径（默认与输出同名 .report.json）")
    ap.add_argument("--edl", default=None, help="可选：输出剪辑点 EDL(JSON) 路径")
    ap.add_argument("--mode", choices=["auto", "plan"], default="auto",
                    help="plan=只出方案不渲染；auto=直接渲染成片（默认）")

    ap.add_argument("--rhythm", choices=list(RHYTHM.keys()), default="natural",
                    help="节奏档位：natural 自然 / tight 紧凑 / compact 极致紧凑")
    ap.add_argument("--noise-db", type=float, default=-35.0,
                    help="静音判定阈值 dB，默认 -35")
    ap.add_argument("--min-cut", type=float, default=None,
                    help="超过多少秒的停顿才删，默认随节奏档位（0.60/0.45/0.35）")
    ap.add_argument("--pad", type=float, default=None,
                    help="每个删除段两端保留的呼吸余量秒数，默认随档位（0.15/0.10/0.08）")
    ap.add_argument("--merge-gap", type=float, default=0.06,
                    help="短于该秒数的语音碎片并入删除，默认 0.06")
    ap.add_argument("--fade-ms", type=float, default=8.0,
                    help="切点音频微淡入淡出毫秒，防爆音，默认 8")
    ap.add_argument("--keep-edge-silence", action="store_true",
                    help="保留片头片尾静音（默认删除）")
    ap.add_argument("--preset", default="medium", help="x264 preset，默认 medium")
    ap.add_argument("--crf", type=int, default=20, help="x264 CRF，默认 20")
    args = ap.parse_args()

    ffmpeg = _find_bin("ffmpeg")
    ffprobe = _find_bin("ffprobe")

    # 档位默认值（显式参数优先）
    tier = RHYTHM[args.rhythm]
    min_cut = args.min_cut if args.min_cut is not None else tier["min_cut"]
    pad = args.pad if args.pad is not None else tier["pad"]

    # 1. 元信息 + 静音检测
    if args.plan_json:
        with open(args.plan_json, "r", encoding="utf-8") as f:
            det = json.load(f)
        duration = float(det["duration"])
        silences = det["silences"]
        has_video = bool(det.get("has_video"))
        has_audio = bool(det.get("has_audio", True))
    else:
        media = probe_media(args.input, ffprobe)
        if not media["has_audio"]:
            sys.exit("[错误] 该文件没有音频流，无法剪辑口播停顿。")
        duration = media["duration"]
        has_video = media["has_video"]
        has_audio = True
        silences = detect_silences(
            args.input, noise_db=args.noise_db, min_silence=min(0.5, min_cut),
            ffmpeg=ffmpeg, duration=duration,
        )

    if not duration:
        sys.exit("[错误] 无法获取视频时长。")

    # 2. 计算剪辑方案
    keep_ranges, del_ranges, removed = compute_cut_plan(
        duration, silences, min_cut, pad, args.merge_gap,
        args.keep_edge_silence,
    )
    timeline = build_timeline(keep_ranges)
    output_duration = round(sum(k[1] - k[0] for k in keep_ranges), 3)
    removed_total = round(duration - output_duration, 3)

    # 3. 输出路径
    stem, ext = os.path.splitext(args.input)
    if args.out:
        output_path = args.out
    else:
        out_ext = ".mp4" if has_video else ".m4a"
        output_path = f"{stem}_cut{out_ext}"

    report_path = args.report or (os.path.splitext(output_path)[0] + ".report.json")
    txt_path = os.path.splitext(report_path)[0] + ".txt"

    report = {
        "input": os.path.abspath(args.input),
        "output": os.path.abspath(output_path) if args.mode == "auto" else None,
        "original_duration": round(duration, 3),
        "output_duration": output_duration,
        "removed_total": removed_total,
        "removed_count": len(removed),
        "kept_count": len(keep_ranges),
        "params": {
            "rhythm": args.rhythm,
            "rhythm_label": tier["label"],
            "noise_db": args.noise_db,
            "min_cut": min_cut,
            "pad": pad,
            "merge_gap": args.merge_gap,
            "fade_ms": args.fade_ms,
            "keep_edge_silence": args.keep_edge_silence,
            "has_video": has_video,
        },
        "removed_ranges": removed,
        "timeline": timeline,
        "silences_detected": silences,
    }

    # 4. 方案模式：只出报告
    if args.mode == "plan":
        write_report(report_path, report)
        write_text_report(txt_path, report)
        print("=" * 56)
        print("剪辑方案（尚未渲染）")
        print("=" * 56)
        print(f"原始 {duration:.2f}s -> 成片约 {output_duration:.2f}s")
        print(f"将删除 {len(removed)} 段长停顿，共 {removed_total:.2f}s；"
              f"保留 {len(keep_ranges)} 个语音片段。")
        print(f"节奏档位：{tier['label']}")
        print(f"JSON 报告：{report_path}")
        print(f"文本报告：{txt_path}")
        print("确认无误后，去掉 --mode plan 重新运行即可渲染成片。")
        return

    # 5. 无需剪辑
    if not del_ranges:
        write_report(report_path, report)
        write_text_report(txt_path, report)
        print("[提示] 未发现超过门槛的长停顿，无需剪辑。")
        print(f"报告：{report_path}")
        return

    # 6. 渲染
    print(f"[渲染] 共 {len(keep_ranges)} 段，正在编码：{output_path}")
    render(args.input, output_path, keep_ranges, has_video,
           args.fade_ms, ffmpeg, args.preset, args.crf)

    # 7. 渲染后校验时长
    actual = probe_duration(output_path, ffprobe)
    if actual and abs(actual - output_duration) > 0.5:
        print(f"[警告] 成片实测时长 {actual:.2f}s 与预期 {output_duration:.2f}s "
              f"偏差较大，请检查音画同步。")
    else:
        print(f"[校验] 成片时长 {actual:.2f}s，符合预期。")

    report["output"] = os.path.abspath(output_path)
    report["actual_output_duration"] = round(actual, 3) if actual else None
    write_report(report_path, report)
    write_text_report(txt_path, report)

    if args.edl:
        fps = 30
        write_edl(args.edl, timeline, fps=fps)
        print(f"[EDL] 剪辑点表已写入：{args.edl}")

    print("=" * 56)
    print(f"[完成] 成片：{output_path}")
    print(f"[完成] 删除 {len(removed)} 段 / {removed_total:.2f}s，"
          f"{duration:.2f}s -> {output_duration:.2f}s")
    print(f"[完成] 报告：{report_path}")
    print("=" * 56)


if __name__ == "__main__":
    main()

"""比较 chat-browser-diff.js / chat-device-diff.js 输出目录里每对 *.before.png / *.after.png。

用法：python scripts/device-visual/pixel-diff.py <截图目录> [--device] [--threshold N]
  --device       裁掉顶部 5% 状态栏与底部 2% 手势条（时间、电量会变）。
  --threshold N  明显变化的门槛：任一像素 R/G/B 任一通道差 > N（默认 18）。
差异按 R/G/B 三通道里最大的那个算（不按亮度，免得纯蓝、暗红的变化被漏掉）；每对有差异的截图生成 *.diff.png。
门槛依据（本轮实测）：同一份样式自比最大通道差 ≤ 4；施工前后计算样式完全一致时，浏览器毛玻璃边缘偶有 ≤ 12；
真机上 3px 宽的竖条是闪烁的输入光标。超过门槛时先重跑同一场景、再自比，排除时序噪声后再看原图。
退出码：0 无明显变化；1 有明显变化、缺少配对或尺寸不同；2 用法错误或目录里没有截图对。
"""
import sys
from pathlib import Path

from PIL import Image, ImageChops


def channel_max(a, b):
    r, g, bl = ImageChops.difference(a, b).split()
    return ImageChops.lighter(ImageChops.lighter(r, g), bl)


def main(folder, device=False, threshold=18):
    folder = Path(folder)
    if not folder.is_dir():
        print(f"目录不存在：{folder}")
        return 2
    befores = {p.name[: -len(".before.png")] for p in folder.glob("*.before.png")}
    afters = {p.name[: -len(".after.png")] for p in folder.glob("*.after.png")}
    names = sorted(befores | afters)
    if not names:
        print(f"{folder} 里没有 *.before.png / *.after.png 截图对")
        return 2
    rows, bad, noisy = [], 0, 0
    for name in names:
        if name not in befores or name not in afters:
            rows.append(f"  {name}: 缺少{'施工前' if name not in befores else '施工后'}截图")
            bad += 1
            continue
        with Image.open(folder / f"{name}.before.png") as a, Image.open(folder / f"{name}.after.png") as b:
            if a.size != b.size:
                rows.append(f"  {name}: 尺寸不同 {a.size} → {b.size}")
                bad += 1
                continue
            a, b = a.convert("RGB"), b.convert("RGB")
            if device:
                box = (0, round(a.height * 0.05), a.width, round(a.height * 0.98))
                a, b = a.crop(box), b.crop(box)
            diff = channel_max(a, b)
            if diff.getbbox() is None:
                continue
            hist = diff.histogram()
            total = diff.width * diff.height
            over = sum(hist[threshold + 1:])
            peak = diff.getextrema()[1]
            ImageChops.difference(a, b).save(folder / f"{name}.diff.png")
            if over:
                bad += 1
            else:
                noisy += 1
            rows.append(f"  {name}: {'明显变化' if over else '细微'} 不同像素 {sum(hist[1:]) / total:.4%}，"
                        f"通道差>{threshold} 的 {over} 个，最大通道差 {peak}，区域 {diff.getbbox()}")
    print(f"截图对 {len(names)}，明显变化或缺失 {bad}，仅细微差异 {noisy}（门槛：通道差 > {threshold}）")
    print("\n".join(rows))
    return 1 if bad else 0


if __name__ == "__main__":
    args, device, threshold = [], False, 18
    argv = sys.argv[1:]
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--device":
            device = True
        elif a == "--threshold" and i + 1 < len(argv) and argv[i + 1].isdigit():
            threshold = int(argv[i + 1])
            i += 1
        elif a.startswith("--threshold=") and a.split("=", 1)[1].isdigit():
            threshold = int(a.split("=", 1)[1])
        elif a.startswith("-"):
            print(f"未知参数：{a}\n{__doc__}")
            sys.exit(2)
        else:
            args.append(a)
        i += 1
    if len(args) != 1:
        print(__doc__)
        sys.exit(2)
    sys.exit(main(args[0], device=device, threshold=threshold))

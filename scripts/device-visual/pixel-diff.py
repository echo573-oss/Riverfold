"""比较 chat-browser-diff.js / chat-device-diff.js 输出目录里每对 *.before.png / *.after.png。

用法：python scripts/device-visual/pixel-diff.py <截图目录> [--device]
  --device：裁掉顶部 5% 状态栏与底部 2% 手势条（时间、电量会变），其余同浏览器。
每对有差异的截图生成 *.diff.png。判读：
  - 浏览器截图在暂停动画后，抗锯齿/合成层抖动的最大亮度差一般 ≤ 6（基线自比约 4）；
  - 亮度差 > 18 的像素才算“明显变化”，真机上 3px 宽的竖条通常是闪烁的输入光标；
  - 有明显变化时先重跑同一场景、再用 --self-check / 同一份 static 自比，排除时序噪声后再看原图。
退出码：存在明显变化（亮度差 > 18）时为 1。
"""
import sys
from pathlib import Path

from PIL import Image, ImageChops


def main(folder, device=False):
    folder = Path(folder)
    pairs = sorted(folder.glob("*.before.png"))
    strong_total, rows = 0, []
    for before in pairs:
        after = before.with_name(before.name.replace(".before.png", ".after.png"))
        if not after.exists():
            rows.append(f"  {before.name}: 缺少施工后截图")
            strong_total += 1
            continue
        with Image.open(before) as a, Image.open(after) as b:
            if a.size != b.size:
                rows.append(f"  {before.name}: 尺寸不同 {a.size} → {b.size}")
                strong_total += 1
                continue
            a, b = a.convert("RGB"), b.convert("RGB")
            if device:
                box = (0, round(a.height * 0.05), a.width, round(a.height * 0.98))
                a, b = a.crop(box), b.crop(box)
            diff = ImageChops.difference(a, b)
            if diff.getbbox() is None:
                continue
            gray = diff.convert("L")
            hist = gray.histogram()
            total = gray.width * gray.height
            strong = sum(hist[19:]) / total
            strong_total += strong > 0
            diff.save(before.with_name(before.name.replace(".before.png", ".diff.png")))
            rows.append(f"  {before.name}: 不同像素 {sum(hist[1:]) / total:.4%}，亮度差>18 的 {strong:.4%}，"
                        f"最大亮度差 {gray.getextrema()[1]}，区域 {gray.getbbox()}")
    print(f"截图对数 {len(pairs)}，有像素差异 {len(rows)}，其中有明显变化 {strong_total}")
    print("\n".join(rows))
    return 1 if strong_total else 0


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if len(args) != 1:
        sys.exit(__doc__)
    sys.exit(main(args[0], device="--device" in sys.argv))

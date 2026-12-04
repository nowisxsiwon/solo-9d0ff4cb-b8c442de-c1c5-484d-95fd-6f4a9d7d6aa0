"""内置样图与纯标准库的缩放阶段实现。

校准缩图任务 CPU 用时需要“内置样图”：本模块用确定性的像素生成规则在
内存里造若干张 RGBA 样图（无外部文件、无第三方依赖，slim 镜像可直接跑），
并提供一个朴素的面积平均（area-average）缩放函数作为“缩放阶段”。

口径说明：

* 像素数据为紧凑 RGBA bytes，每张样图尺寸不同，以代表不同批次的照片；
* 缩放阶段即 ``resize_area``：按目标像素覆盖的源像素区域做面积平均，
  纯 Python 逐像素循环，单张约数毫秒 CPU（与运行机器有关），足以稳定测量；
* 测量只统计**本进程 CPU 用时**（``time.process_time``），不含线程等待、
  网络与请求排队时间。
"""

from __future__ import annotations

import time

# 样图尺寸（宽, 高）；统一缩到 32x32，单张约数毫秒 CPU。
# 选定 8 张是为了让运维按 1..8 张选样本量；尺寸刻意从小到大铺开。
_SAMPLE_DIMENSIONS: list[tuple[int, int]] = [
    (48, 48),
    (56, 48),
    (64, 52),
    (72, 56),
    (60, 60),
    (80, 60),
    (88, 64),
    (96, 72),
]
TARGET_WIDTH = 32
TARGET_HEIGHT = 32


class SampleImage:
    """一张内存中的 RGBA 样图。"""

    def __init__(self, sample_id: str, width: int, height: int,
                 pixels: bytes, seed: int) -> None:
        self.id = sample_id
        self.width = width
        self.height = height
        self.pixels = pixels
        self.seed = seed

    def to_meta(self) -> dict[str, object]:
        return {
            "id": self.id,
            "width": self.width,
            "height": self.height,
            "target_width": TARGET_WIDTH,
            "target_height": TARGET_HEIGHT,
            "bytes": len(self.pixels),
        }


def _generate_pixels(width: int, height: int, seed: int) -> bytes:
    """确定性伪照片像素：渐变 + 周期纹理，保证不同样图内容不同。"""
    pixels = bytearray(width * height * 4)
    i = 0
    for y in range(height):
        for x in range(width):
            mixed = (x * 1103 + y * 7919 + seed * 97) & 0xFFFF
            pixels[i] = (mixed * 7) & 0xFF          # R
            pixels[i + 1] = (mixed * 13) & 0xFF     # G
            pixels[i + 2] = (mixed * 29 + x) & 0xFF  # B
            pixels[i + 3] = 255                      # A
            i += 4
    return bytes(pixels)


def build_samples() -> list[SampleImage]:
    """生成全部内置样图（每次调用内容确定，便于重测与核对）。"""
    samples: list[SampleImage] = []
    for index, (width, height) in enumerate(_SAMPLE_DIMENSIONS, start=1):
        seed = index * 31 + 7
        pixels = _generate_pixels(width, height, seed)
        samples.append(SampleImage(
            sample_id=f"sample-{index}",
            width=width,
            height=height,
            pixels=pixels,
            seed=seed,
        ))
    return samples


def resize_area(image: SampleImage,
                target_width: int = TARGET_WIDTH,
                target_height: int = TARGET_HEIGHT) -> bytes:
    """把样图按面积平均缩放到目标尺寸，返回目标 RGBA bytes。

    目标像素 (tx, ty) 覆盖源像素区间
    ``[floor(tx*sw/tw), floor((tx+1)*sw/tw)) x [floor(ty*sh/th), ...)``，
    对区间内全部源像素的各通道取整平均。源/目标尺寸相同则原样返回。
    """
    sw, sh = image.width, image.height
    source = image.pixels
    if target_width == sw and target_height == sh:
        return source
    if target_width <= 0 or target_height <= 0:
        raise ValueError("目标宽高必须为正整数")

    out = bytearray(target_width * target_height * 4)
    for ty in range(target_height):
        sy0 = ty * sh // target_height
        sy1 = max(sy0 + 1, (ty + 1) * sh // target_height)
        for tx in range(target_width):
            sx0 = tx * sw // target_width
            sx1 = max(sx0 + 1, (tx + 1) * sw // target_width)
            acc_r = acc_g = acc_b = acc_a = count = 0
            for sy in range(sy0, sy1):
                row_base = sy * sw * 4
                for sx in range(sx0, sx1):
                    k = row_base + sx * 4
                    acc_r += source[k]
                    acc_g += source[k + 1]
                    acc_b += source[k + 2]
                    acc_a += source[k + 3]
                    count += 1
            o = (ty * target_width + tx) * 4
            out[o] = acc_r // count
            out[o + 1] = acc_g // count
            out[o + 2] = acc_b // count
            out[o + 3] = acc_a // count
    return bytes(out)


def measure_resize_cpu(image: SampleImage) -> tuple[int, int]:
    """测量一张样图“缩放阶段”的本进程 CPU 用时。

    返回 ``(cpu_ms, wall_ms)``，均为整数毫秒；``cpu_ms`` 用
    ``time.process_time``（只含本进程用户/系统态 CPU，不含等待），
    ``wall_ms`` 用 ``time.monotonic``，用于与仿真执行时段做重叠判断。
    """
    wall_start = time.monotonic()
    cpu_start = time.process_time()
    resize_area(image)
    cpu_end = time.process_time()
    wall_end = time.monotonic()
    cpu_ms = round((cpu_end - cpu_start) * 1000.0)
    wall_ms = round((wall_end - wall_start) * 1000.0)
    return cpu_ms, wall_ms
